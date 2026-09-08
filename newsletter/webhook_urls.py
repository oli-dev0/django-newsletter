from django.urls import path

from . import webhook_views


app_name = 'newsletter_webhook'

urlpatterns = [
    path('', webhook_views.mailtrap_webhook, name='mailtrap'),
]
