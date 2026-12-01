"""URL của Đấu trường, gắn dưới /doi-khang/ trong hcmus/urls.py."""
from django.urls import path

from hcmus.doikhang import views

urlpatterns = [
    path('', views.arena_list, name='hcmus_dk_danh_sach'),
    path('<slug:slug>/', views.arena, name='hcmus_dk_dau_truong'),
    path('<slug:slug>/nop/', views.submit, name='hcmus_dk_nop'),
    path('<slug:slug>/chay/', views.run, name='hcmus_dk_chay'),
    path('<slug:slug>/bo-khoi-dau.zip', views.starter_kit, name='hcmus_dk_bo_khoi_dau'),
    path('<slug:slug>/chien-thuat/<int:ct_id>/', views.strategy, name='hcmus_dk_chien_thuat'),
    path('<slug:slug>/chien-thuat/<int:ct_id>/an/', views.hide_strategy, name='hcmus_dk_an'),
    path('<slug:slug>/tran/<int:tran_id>/', views.match, name='hcmus_dk_tran'),
    path('<slug:slug>/tran/<int:tran_id>/trang-thai.json', views.status,
         name='hcmus_dk_trang_thai'),
    path('<slug:slug>/tran/<int:tran_id>/nhat-ky.jsonl', views.log, name='hcmus_dk_nhat_ky'),
]
