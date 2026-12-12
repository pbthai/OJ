"""Đấu trường đối kháng hai phe cho lớp thực hành (FIT-HCMUS).

Sinh viên nộp mã chiến thuật C++, hệ thống dịch trong container và cho đấu với bot
của giảng viên hoặc với nhau, rồi phát lại trận trên site. Hợp đồng kỹ thuật nằm ở
monhoc/2026A/CSC10003-PPLTHuongDoiTuong/doikhang/tranhmo/HOP-DONG.md.

Chia module:
  kiem_tep, khung, runner, bo_dau_truong   thuần Python, không import Django, để kiểm
                                            được bằng python3 trơn
  models, quyen, signals, tasks, views, urls, admin   phần gắn với Django

Gói này cố ý KHÔNG import gì ở đây: models.py của hcmus nạp hcmus.doikhang.models,
còn các module thuần phải nạp được khi không có Django.
"""
