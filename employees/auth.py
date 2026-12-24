import datetime
from io import BytesIO

from django.core import signing
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from PIL import Image, ImageOps, UnidentifiedImageError
from rest_framework import serializers
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from accounts.models import PhoneOTP
from accounts.otp import OTPSendError, deliver_otp, generate_code
from accounts.serializers import OTPRequestSerializer, OTPVerifySerializer
from accounts.views import OTP_REQUESTS_PER_WINDOW, OTP_REQUEST_WINDOW, _check_otp
from venues.storage import MAX_FILE_SIZE

from .models import Employee, EmployeePhoto

PURPOSE = PhoneOTP.Purpose.EMPLOYEE
SESSION_SALT = 'hapvoo.employee.session'
REGISTRATION_SALT = 'hapvoo.employee.registration'


class PrivateResponse:
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response


def employee_record(employee, *, include_details=False):
    record = {
        'id': employee.pk,
        'employeeId': employee.employee_id,
        'name': employee.name,
        'status': employee.status,
        'active': employee.is_active,
        'hasPhoto': employee.registered_at is not None,
    }
    if include_details:
        record.update(
            phone=employee.phone, email=employee.email, address=employee.address,
            invited=bool(employee.invited_by_id), registeredAt=employee.registered_at,
        )
    return record


def read_bearer(request, *, salt, max_age):
    parts = get_authorization_header(request).split()
    if not parts:
        return None
    if len(parts) != 2 or parts[0].lower() != b'bearer':
        raise AuthenticationFailed('Invalid employee session.')
    try:
        return signing.loads(parts[1].decode('ascii'), salt=salt, max_age=max_age)
    except (signing.BadSignature, UnicodeError) as error:
        raise AuthenticationFailed('Employee session expired. Verify your mobile number again.') from error


class EmployeeAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return 'Bearer'

    def authenticate(self, request):
        claims = read_bearer(request, salt=SESSION_SALT, max_age=datetime.timedelta(hours=12))
        if claims is None:
            return None
        employee = Employee.objects.filter(pk=claims['employee']).first()
        if employee is None or not employee.has_access or employee.session_version != claims['version']:
            raise AuthenticationFailed('Employee dashboard access is unavailable. Sign in again.')
        return employee, claims


class EmployeeView(PrivateResponse, APIView):
    authentication_classes = [EmployeeAuthentication]
    permission_classes = [IsAuthenticated]


class PublicAuthView(PrivateResponse, APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'


class RequestOTPView(PublicAuthView):
    @transaction.atomic
    def post(self, request):
        serializer = OTPRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data['phone']
        Employee.objects.select_for_update().get_or_create(phone=phone)
        recent = PhoneOTP.objects.filter(phone=phone, created_at__gte=timezone.now() - OTP_REQUEST_WINDOW)
        if recent.count() >= OTP_REQUESTS_PER_WINDOW:
            return Response({'message': 'Too many OTP requests. Try again in a few minutes.'}, status=429)

        code = generate_code()
        try:
            deliver_otp(code, phone)
        except OTPSendError:
            return Response({'message': 'Could not send the OTP. Try again shortly.'}, status=502)

        PhoneOTP.objects.filter(phone=phone, purpose=PURPOSE, used=False).update(used=True)
        PhoneOTP.objects.create(
            phone=phone, purpose=PURPOSE, code_hash=make_password(code),
            expires_at=timezone.now() + datetime.timedelta(minutes=PhoneOTP.LIFETIME_MINUTES),
        )
        return Response({'sentTo': phone})


class VerifyOTPView(PublicAuthView):
    @transaction.atomic
    def post(self, request):
        serializer = OTPVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone, code = (serializer.validated_data[key] for key in ('phone', 'otp'))
        employee = Employee.objects.select_for_update().filter(phone=phone).first()
        if employee is None:
            return Response({'message': 'Request a new OTP first.'}, status=401)
        otp, error = _check_otp(phone, code, PURPOSE)
        if error is not None:
            return error
        otp.used = otp.verified = True
        otp.save(update_fields=['used', 'verified'])

        if employee.status == Employee.Status.PROFILE_REQUIRED:
            return Response({
                'status': employee.status,
                'registrationToken': signing.dumps({'employee': employee.pk}, salt=REGISTRATION_SALT),
            })
        data = {'status': employee.status, 'active': employee.is_active}
        if employee.has_access:
            data['token'] = signing.dumps(
                {'employee': employee.pk, 'version': employee.session_version}, salt=SESSION_SALT,
            )
        return Response(data)


class ProfileFields(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    email = serializers.EmailField(max_length=254)
    address = serializers.CharField(max_length=500)


def photo_bytes(upload):
    if upload.size > MAX_FILE_SIZE:
        raise serializers.ValidationError({'photo': 'Choose a photograph of 5 MB or less.'})
    try:
        with Image.open(upload, formats=['JPEG', 'PNG', 'WEBP']) as image:
            if image.width * image.height > 20_000_000:
                raise ValueError('Image too large')
            image = ImageOps.exif_transpose(image)
            image.thumbnail((768, 768))
            output = BytesIO()
            image.convert('RGB').save(output, format='JPEG', quality=88)
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as error:
        raise serializers.ValidationError({'photo': 'Choose a valid JPG, PNG or WebP photograph.'}) from error


class RegistrationFields(ProfileFields):
    photo = serializers.FileField()

    def validate_photo(self, upload):
        return photo_bytes(upload)


class RegisterView(PublicAuthView):
    def get_authenticate_header(self, request):
        return 'Bearer'

    @transaction.atomic
    def post(self, request):
        claims = read_bearer(request, salt=REGISTRATION_SALT, max_age=datetime.timedelta(minutes=30))
        if claims is None:
            raise PermissionDenied('Verify your mobile number first.')
        employee = Employee.objects.select_for_update().filter(pk=claims['employee']).first()
        if employee is None or employee.status != Employee.Status.PROFILE_REQUIRED:
            return Response({'message': 'Registration has already been submitted.'}, status=409)
        serializer = RegistrationFields(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        EmployeePhoto.objects.create(employee=employee, content=data.pop('photo'))
        for field, value in data.items():
            setattr(employee, field, value)
        employee.status = Employee.Status.PENDING
        employee.registered_at = timezone.now()
        employee.save(update_fields=[*data, 'status', 'registered_at'])
        return Response(employee_record(employee), status=201)


def photograph(employee_id):
    photo = EmployeePhoto.objects.filter(employee_id=employee_id).first()
    if photo is None:
        raise NotFound('Photograph not found.')
    response = HttpResponse(bytes(photo.content), content_type='image/jpeg')
    response['X-Content-Type-Options'] = 'nosniff'
    return response


class MyPhotoView(EmployeeView):
    def get(self, request):
        return photograph(request.user.pk)
