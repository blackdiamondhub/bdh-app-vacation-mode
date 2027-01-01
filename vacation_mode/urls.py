from django.urls import path
from . import views, views_lights

urlpatterns = [
    path('', views.vacation_mode_view, name='vacation_mode'),
    path('api/execute/', views.execute_view, name='vacation_mode_execute'),
    path('api/status/<str:run_id>/', views.status_view, name='vacation_mode_status'),
    path('api/state/', views.state_view, name='vacation_mode_state'),
    path('api/modes/status/', views.bdl_modes_status_view, name='bdl_modes_status'),
    path('api/modes/command/', views.bdl_modes_command_view, name='bdl_modes_command'),
    path('lights/', views_lights.settings_view, name='vacation_mode_lights'),
    path('lights/card/', views_lights.card_view, name='vacation_mode_lights_card'),
    path('lights/toggle/', views_lights.toggle_view, name='vacation_mode_lights_toggle'),
    path('lights/slots/new/', views_lights.slot_view, name='vacation_mode_lights_new'),
    path('lights/slots/check/', views_lights.check_view, name='vacation_mode_lights_check'),
    path('lights/slots/<str:sid>/', views_lights.slot_view, name='vacation_mode_lights_slot'),
    path('lights/slots/<str:sid>/remove/', views_lights.remove_view, name='vacation_mode_lights_remove'),
]
