# 暴雨新增积水核查（Flask + Docker Compose）

用灾前、灾后两期影像的判读 CSV，在统一矩形核查范围内逐处判定状态，
按两期状态组合统计精确面积，支持影像临时排除后联动重算，并可下钻查看
每个区块的矩形坐标与两期最高优先级的全部片号。

## 快速启动

```bash
docker compose up --build
# 浏览器打开 http://localhost:5000
```

本地不用 Docker 时：

```bash
pip install -r requirements.txt
python -m gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 8 app.app:app
# 或开发模式：python -m flask --app app.app run --debug
```

## CSV 格式

每期一个 CSV，**每期最多 40 条**，UTF-8（带不带 BOM 均可）或 GBK 编码，
表头支持下列中英文别名：

| 列 | 别名示例 | 说明 |
| --- | --- | --- |
| 片号 | `片号` / `frame` | 影像标识，同期可重复出现多行 |
| 优先级 | `优先级` / `priority` | 整数，**数值越大优先级越高** |
| xmin, ymin, xmax, ymax | `xmin/ymin/xmax/ymax` | 同一投影下的整数米，要求 min &lt; max |
| 判读结果 | `判读结果` / `result` | `干地`（dry）或 `积水`（water） |

页面上每期卡片都有「下载示例」。

## 判定规则

1. 对核查范围内任意一处，逐期取**覆盖该处的最高优先级**判读记录。
2. 最高优先级的记录里同时存在干地与积水 → 记 **冲突**。
3. 该处没有任何记录覆盖 → 记 **缺判**。
4. 两期状态各有 4 种（积水 / 干地 / 冲突 / 缺判），组成 4×4 面积矩阵；
   每一处在矩阵中**只计一次**，矩阵总面积恒等于核查范围面积。
5. **新增积水**：灾后为积水且灾前不是积水的组合格，页面高亮并汇总面积。
6. 点击任意非零面积格，下钻查看该组合下全部区块的矩形坐标，以及两期
   各自最高优先级的**全部片号**。
7. 在期别卡片中取消勾选即可临时排除影像，面积与明细按剩余证据立即重算；
   重新勾选即恢复。
8. 上传或校验失败时只提示错误，**不会清空或覆盖当前结果**。

## 算法说明：坐标压缩平面剖分

核查矩形与所有相关判读矩形的边界共同构成 x/y 切分线，形成初等网格。
每个网格单元内部，任一时期的覆盖关系恒定，因此单元状态恒定；同行相邻
且「两期状态 + 两期命中片号集合」完全相同的单元合并为一个下钻区块。

网格数量只取决于矩形边数（即记录条数，上限 40 → 每维 ≤ 81 条边），
**与坐标的绝对跨度无关**：同样记录数把坐标放大任意倍数，网格数、区块数
不变，仅面积按尺度变化（见 `tests/test_logic.py::test_span_invariance_same_record_count`）。

## 测试

```bash
python -m unittest discover -s tests -v
```

- `tests/test_logic.py`：优先级覆盖、冲突、缺判、裁剪、排除、跨度无关性、CSV 解析。
- `tests/test_app.py`：完整 HTTP 流程、上传失败保留当前结果、排除联动与明细。

## 目录结构

```
app/            Flask 应用与核心纯算法（logic.py 不依赖 Web 框架）
templates/      核查页模板
static/         样式与原生 JS（无前端构建步骤）
tests/          unittest 测试
Dockerfile / docker-compose.yml / requirements.txt
```

## 数据与会话

上传的 CSV 仅在请求中解析为记录，保存在**服务端内存会话**中（不落地磁盘、
不写数据库）；浏览器 cookie 只保存一个随机 ID（HttpOnly），因此不受 4KB
cookie 容量限制，适合单容器（compose 配置为单 worker 多线程）的小型核查
工具。会话空闲 12 小时过期，服务重启后清空。如需多实例水平扩展或持久化，
可把 `app/app.py` 中的 `_sessions` 换成 Redis 等共享存储。
