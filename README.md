# 薄片圈注取图服务

岩样薄片复拍后，学生凭讲义上的**圈注号**仍能取到同一块矿物的近照。

- FastAPI 提供单张薄片的登记 / 换图 / 取图接口（交互式文档：`/docs`）
- SQLite 保存圈注、图组与在用（active）图组；PNG 文件落盘到数据目录
- **入库一致性**：上传先原子写盘（`.tmp` -> fsync -> rename）并回读完整
  解码校验，通过后才写数据库。写盘失败返回 503，列表里不会出现这张图；
  进程写到一半退出留下的 `pending` 记录、临时文件和孤儿 PNG 在重启时清理。
- **旧数据卷迁移**：旧库无 `state` 列时自动加列并按 `legacy` 逐张完整解码
  校验；完好照片转 `ready` 重启后照常可用，缺失 / 截断 / 损坏的照片标
  `broken`，不参与列表、圈注登记、取图选图和整组启用的覆盖检查。
- 每张 PNG 登记三件几何信息：
  - 原图左上角在薄片坐标系中的微米坐标 `(x0, y0)`（X 向右、Y 向下，单位 μm）
  - 每像素微米数 `scale`（μm/px，越小分辨率越高）
  - 顺时针转正角度 `rotation`，仅允许 0 / 90 / 180 / 270 度
- 教师按薄片坐标登记矩形圈注，**必须有一张现用可用图能整块盖全**，否则
  422 拒绝并报出圈注号
- 按圈注号取图：在**在用图组的可用照片**中选能盖全且 `scale` 最小
  （分辨率最高）的一张，转正后按圈注边界**向外取整**裁 PNG；没有任何
  可用图能盖全时返回 422，`annotation_nos` / `missing_annotation_nos`
  给出缺图圈注号，不再 500
- 整组换图：新图先以 staging 图组上传，期间登记 / 取图照常走原 active 组；
  启用新组时核对当时全部圈注，若某个圈注**只能靠坏图盖全**，同样视为盖
  不全，返回圈注号并继续照用原组

## 目录

```
app/            FastAPI 服务（几何换算、SQLite、接口）
tests/          端到端自测（含像素探针验证转正/裁图几何）
scripts/        生成 /docs 演示用 PNG 与演示数据
Dockerfile
docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务： http://localhost:8000   交互文档： http://localhost:8000/docs
# SQLite 与 PNG 持久化在命名卷 petro-data -> /data
```

## /docs 演示流程（也可用 scripts 生成的 PNG 上传）

```bash
# 1. 生成两套演示图到 demo-images/（A 组在用、B 组可整组替换、C 组故意盖不全）
python scripts/gen_demo_images.py demo-images
```

然后在 `/docs` 依次：

1. `POST /api/sections` 建薄片（body 留 `{}` 即自动编号，或指定
   `{"section_id":"demo"}`）
2. `POST /api/groups` 给该薄片建图组，拿到 `group_id`
3. `POST /api/groups/{group_id}/images` 逐张上传 PNG，表单填
   `x0 / y0 / scale / rotation`（演示坐标见脚本输出）
4. `POST /api/groups/{group_id}/activate` 启用第一组
5. `POST /api/sections/{section_id}/annotations` 按圈注号登记矩形
   （盖不全的会被 422 拒绝）
6. `GET /api/sections/{section_id}/annotations/{annotation_no}/image`
   取裁好的 PNG（响应头带命中图片、scale、裁剪窗口）；无可用图能盖全时
   422 并返回 `annotation_nos` / `missing_annotation_nos`
7. 再建第二个图组并上传复拍图，`activate`：
   - 全部圈注可裁全 → 新组生效，旧组标 retired
   - 有圈注盖不全（含只能靠坏图盖全）→ 422 列出圈注号，原组保持 active，
     登记 / 取图不受影响

## 本地自测

```bash
pip install -r requirements.txt pytest httpx
pytest -q
python scripts/verify_storage.py   # 真实子进程模拟写盘中断 + 旧卷迁移
```

## 存储一致性实测

`scripts/verify_storage.py` 用子进程在写盘关键点 `os._exit(9)` 模拟进程被杀：

- rename 前被杀：只留下 `.tmp`，数据库无记录；重启后清理
- rename 后被被杀：留下无记录孤儿 PNG；重启后清理，不参与列表 / 取图
- 写盘 ENOSPC：接口报错，不留记录与文件
- 旧 schema 数据卷（无 `state` 列）：完好图转 `ready` 仍可取图，截断 /
  缺文件记录转 `broken`，不参与列表、圈注登记和启用覆盖检查

`GET /health` 会返回本次启动的迁移统计
`{"storage_reconcile": {"ready": N, "broken": N, "discarded": N}}`。
