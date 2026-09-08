from django.urls import path

from . import views


app_name = 'newsletter'

urlpatterns = [
    path('<slug:site_slug>/subscribe/', views.subscribe_view, name='subscribe'),
    path('<slug:site_slug>/confirm/<str:token>/', views.confirm_view, name='confirm'),
    path('<slug:site_slug>/unsubscribe/<str:token>/', views.unsubscribe_view, name='unsubscribe'),
]
