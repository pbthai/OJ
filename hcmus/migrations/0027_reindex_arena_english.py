# 0026 đã đổi tên cột và hai chỉ mục trên DB đúng rồi (dk_match_arena_creator_idx,
# dk_strategy_arena_author_idx đã nằm trên các cột mới). Chỉ cần đồng bộ TRẠNG THÁI
# migration của Django cho khớp model, KHÔNG đụng DB: tránh lỗi _create_missing_fk_index
# của backend MySQL khi remove_index chạy sau RenameField (nó tra cột theo tên cũ).
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('hcmus', '0026_rename_arena_strategy_match'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveIndex(model_name='match', name='dk_match_arena_creator_idx'),
                migrations.RemoveIndex(model_name='strategy', name='dk_strategy_arena_author_idx'),
                migrations.AddIndex(
                    model_name='match',
                    index=models.Index(fields=['arena', 'creator', 'created_at'], name='dk_match_arena_creator_idx'),
                ),
                migrations.AddIndex(
                    model_name='strategy',
                    index=models.Index(fields=['arena', 'author', 'hidden'], name='dk_strategy_arena_author_idx'),
                ),
            ],
            database_operations=[],
        ),
    ]
