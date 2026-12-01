from django.urls import path

from . import views

urlpatterns = [
    path("activities/", views.activity_list, name="activity_list"),
    path("activities/start/", views.activity_start, name="activity_start"),
    path("activities/log/", views.activity_manual, name="activity_manual"),
    path("activities/manage/", views.admin_activity_list, name="admin_activity_list"),
    path("activities/<int:pk>/", views.activity_detail, name="activity_detail"),
    path("activities/<int:pk>/point/", views.activity_point, name="activity_point"),
    path("activities/<int:pk>/finish/", views.activity_finish, name="activity_finish"),
    path("activities/<int:pk>/cancel/", views.activity_cancel, name="activity_cancel"),
    path("activities/<int:pk>/edit/", views.activity_edit, name="activity_edit"),
    path("activities/<int:pk>/delete/", views.activity_delete, name="activity_delete"),
]
