"""Provider fixtures: display naming must never move a selected point."""
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings

from . import geocoding


def component(kind, name):
    return {'long_name': name, 'short_name': name, 'types': [kind, 'political']}


@override_settings(GEOCODER_PROVIDER='google', GOOGLE_GEOCODING_API_KEY='test-key')
class LocationDisplayTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def test_neighbourhood_and_deep_sublocalities_precede_broad_areas(self):
        parts = [component('sublocality_level_1', 'West Ward'),
                 component('sublocality_level_2', 'Central Quarter'),
                 component('neighborhood', 'Oak Gardens'),
                 component('locality', 'River City')]
        for raw in (parts, list(reversed(parts))):
            row = geocoding._google_row(geocoding._components(raw, 'long_name', 'short_name'))
            self.assertEqual(row['locality'], 'Oak Gardens')
            self.assertEqual(row['verifiedCity'], 'River City')
        self.assertEqual(geocoding._google_names(geocoding._components(parts[:2], 'long_name', 'short_name')),
                         ('Central Quarter', None))

    def test_district_is_not_a_verified_city_but_event_matching_key_is_preserved(self):
        parts = [component('sublocality_level_1', 'Oak Gardens'),
                 component('administrative_area_level_3', 'River District')]
        row = geocoding._google_row(geocoding._components(parts, 'long_name', 'short_name'))
        self.assertEqual(row['locality'], 'Oak Gardens')
        self.assertEqual(row['city'], 'River District')
        self.assertFalse(row['cityVerified'])
        self.assertEqual(row['verifiedCity'], '')

    def test_postal_town_city_only_and_missing_components(self):
        for kind in ('locality', 'postal_town'):
            row = geocoding._google_row(geocoding._components([component(kind, 'River City')], 'long_name', 'short_name'))
            self.assertEqual(row['locality'], 'River City')
            self.assertEqual(row['verifiedCity'], 'River City')
        self.assertIsNone(geocoding._google_row({}))
        row = geocoding._google_row({}, formatted='Unnamed Road, River District, Country')
        self.assertEqual(row['label'], 'Unnamed Road')
        self.assertFalse(row['cityVerified'])

    def test_search_and_places_keep_exact_point_address_id_and_same_display(self):
        parts = [component('neighborhood', 'Oak Gardens'), component('locality', 'River City')]
        full = 'A full address longer than the old truncation limit, ' * 8
        result = {'place_id': 'ChIJlocation00001', 'formatted_address': full,
                  'geometry': {'location': {'lat': 17.4075789, 'lng': 78.6005299}}, 'address_components': parts}
        with patch.object(geocoding, '_google_get', return_value=[result]):
            search = geocoding._google_search('Oak Gardens')[0]
        details = {'id': result['place_id'], 'formattedAddress': full,
                   'location': {'latitude': 17.4075789, 'longitude': 78.6005299},
                   'addressComponents': [{'longText': p['long_name'], 'types': p['types']} for p in parts]}
        with patch.object(geocoding, '_places_call', return_value=details):
            picked = geocoding._places_details(result['place_id'])
        self.assertEqual(search, picked)
        self.assertEqual(search['formattedAddress'], full.strip())
        self.assertEqual(search['placeId'], result['place_id'])
        self.assertEqual((search['lat'], search['lng']), (17.4075789, 78.6005299))

    def test_reverse_enriches_from_same_response_without_changing_pin_or_event_key(self):
        first = {'place_id': 'ChIJstreet000001', 'formatted_address': '12 Test Road, Oak Gardens',
                 'address_components': [component('administrative_area_level_3', 'River District')],
                 'geometry': {'location': {'lat': 1, 'lng': 2}}}
        area = {'address_components': [component('neighborhood', 'Oak Gardens'), component('locality', 'River City')]}
        with patch.object(geocoding, '_google_get', return_value=[first, area]) as request:
            row = geocoding._google_reverse(17.408, 78.601)
        request.assert_called_once_with({'latlng': '17.408,78.601'})
        self.assertEqual(row['locality'], 'Oak Gardens')
        self.assertEqual(row['verifiedCity'], 'River City')
        self.assertEqual(row['city'], 'River District')
        self.assertEqual(row['placeId'], first['place_id'])
        self.assertEqual(row['formattedAddress'], first['formatted_address'])
        self.assertNotIn('lat', row)
        self.assertNotIn('lng', row)

    def test_reverse_does_not_merge_a_conflicting_city(self):
        first = {'address_components': [component('locality', 'River City')]}
        other = {'address_components': [component('locality', 'Other City'), component('neighborhood', 'Wrong Area')]}
        with patch.object(geocoding, '_google_get', return_value=[first, other]):
            row = geocoding._google_reverse(17.408, 78.601)
        self.assertEqual(row['locality'], 'River City')

    def test_osm_neighbourhood_wins_over_business_name_and_county_is_not_verified(self):
        row = geocoding._nominatim_row({'name': 'A Shopping Mall', 'lat': 17.408, 'lon': 78.601,
                                      'address': {'neighbourhood': 'Oak Gardens', 'county': 'River County'}})
        self.assertEqual(row['locality'], 'Oak Gardens')
        self.assertEqual(row['city'], 'River County')
        self.assertFalse(row['cityVerified'])

    def test_google_full_addresses_are_not_persisted_in_response_cache(self):
        with patch.object(geocoding, '_google_search', return_value=[{'label': 'Oak Gardens', 'provider': 'google'}]) as request:
            geocoding.search_places('Oak Gardens')
            geocoding.search_places('Oak Gardens')
        self.assertEqual(request.call_count, 2)
