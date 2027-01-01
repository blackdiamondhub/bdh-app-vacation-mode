from django.apps import AppConfig


class VacationModeConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'vacation_mode'

    def ready(self):
        from .lights import worker

        if worker.is_server():
            worker.start()
