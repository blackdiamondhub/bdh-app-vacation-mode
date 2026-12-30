"""URLs for running the tests on their own: the app mounted at /vacation_mode/, as in the hub."""
from django.urls import include, path

urlpatterns = [path("vacation_mode/", include("vacation_mode.urls"))]
