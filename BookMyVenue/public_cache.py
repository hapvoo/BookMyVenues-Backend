from functools import wraps

from django.utils.cache import patch_cache_control
from django.views.decorators.cache import cache_page

from adminpanel.models import Settings


def public_version():
    return Settings.objects.filter(pk=1).values_list('public_version', flat=True).first() or 0


def cache_public_catalogue(seconds):
    """Cache catalogue queries against the shared homepage content version."""
    def decorate(view):
        @wraps(view)
        def cached(request, *args, **kwargs):
            versioned = cache_page(seconds, key_prefix=f'catalogue:{public_version()}')(view)
            response = versioned(request, *args, **kwargs)
            # Always consult the origin so a new version is visible on refresh.
            patch_cache_control(response, no_cache=True)
            return response
        return cached
    return decorate
