# AI幸运猜数字

这是一个与原选号项目并行的独立移动端 Web 应用。它只使用 Python `secrets.SystemRandom` 按彩票规则生成号码，不读取历史开奖数据，不加载旧选号引擎，也不提供策略版本或回测指标。

支持三种彩票：

- 快乐8：1–80 中随机选择 5–11 个号码，默认 11 个；
- 双色球：红球 1–33 选 6 个，蓝球 1–16 选 1 个；
- 大乐透：前区 1–35 选 5 个，后区 1–12 选 2 个。

游客可以直接选号，结果只显示在当前页面（无权查看历史，但系统会为管理员审计保留 240 小时记录）。注册并登录后，自己生成的号码会保存 240 小时；普通用户只能查看和删除自己的记录，管理员可以查看和删除所有用户（含游客）的记录。

## 本地运行

需要 Python 3.11+。在当前目录执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
LUCKY_RANDOM_ADMIN_PASSWORD='换成你自己的强密码' \
  .venv/bin/uvicorn app:app --no-proxy-headers --host 127.0.0.1 --port 8019
```

浏览器访问 `http://127.0.0.1:8019/`。也可以先导出配置再启动：

```bash
export LUCKY_RANDOM_ADMIN_PASSWORD='换成你自己的强密码'
.venv/bin/uvicorn app:app --no-proxy-headers --host 127.0.0.1 --port 8019
```

应用会在 `data/` 中自动生成 `.lucky_random_session_secret`，并使用 `data/lucky-random.sqlite3` 保存账号、登录用户及游客的选号记录和限流事件。不要把这些运行时文件提交或上传为初始文件。

## 接口

- `GET /?lottery=kl8|ssq|dlt&count=...`：随机选号首页；快乐8的 `count` 可为 5–11；
- `GET /healthz`：健康检查接口，验证数据库连通性；
- `POST /api/recommendation`：生成一组随机号码。请求体为 `lottery` 和可选的 `count`，需要 CSRF token；按来访者真实 IP（默认只信任回环地址，其他代理须配置 `LUCKY_RANDOM_TRUSTED_PROXIES`）执行每分钟限流，游客返回 `saved: false` 且不可查历史，服务端仍记录供管理员审计；
- `GET /analysis`：登录后查看最近 240 小时的选号记录；
- `GET /api/history`：按时间倒序，每页 50 条，返回 page、page_size 和 has_next。管理员范围包含全部用户与游客，可用 lottery 筛选；
- `GET /api/history/export`：登录后按当前权限及彩种分批导出全部有效记录，不限页码；
- `POST /api/history/delete`：登录后按 `record_id` 删除当前有权操作的记录；
- `GET/POST /login`、`GET/POST /register`、`POST /logout`、`GET /member`：账号操作。

响应中的 `selection` 形状为：

```json
{"numbers": [1, 2, 3, 4, 5]}
```

```json
{"red": [1, 2, 3, 4, 5, 6], "blue": [7]}
```

```json
{"front": [1, 2, 3, 4, 5], "back": [1, 2]}
```

服务端会再次校验范围、数量和重复号码。历史页的 `/analysis` 名称是兼容页面入口，内容是“AI幸运猜数字”选号历史，不是走势分析页面；旧的 `/api/analysis` 接口不存在。

## Docker Compose

Compose 服务名为 `lucky-random`，容器端口为 `8019`，默认只绑定服务器本机的 `127.0.0.1:8019`。容器只复制本随机应用需要的 Python 模块、模板和静态资源，并只读写挂载 `./data:/app/data`；旧引擎、历史开奖文件和旧项目数据库不会参与运行。

镜像由 GitHub Actions 构建，支持 Linux AMD64 和 ARM64。默认拉取 `ghcr.io/ohbaby30/lucky-number:latest`，可在 `server.env` 中用 `LUCKY_NUMBER_TAG` 指定版本。主分支构建发布到 `edge`，稳定版来自正式标签。

在空的部署目录中首次安装，先下载配置文件并设置管理员密码。已有实例请保留原有 `server.env` 和整个 `data/` 目录。

```bash
curl -fL https://raw.githubusercontent.com/ohbaby30/lucky-number/main/docker-compose.yml -o docker-compose.yml
test -f ./server.env || curl -fL https://raw.githubusercontent.com/ohbaby30/lucky-number/main/server.env.example -o server.env
chmod 600 ./server.env
vi ./server.env
mkdir -p ./data
# 首次部署时确认容器 UID 1000 对 ./data 有读写权限
```

启动或更新镜像前备份配置和数据。使用私有包时，需先登录 ghcr.io。

```bash
docker compose --env-file ./server.env config --quiet
docker compose --env-file ./server.env pull
docker compose --env-file ./server.env up -d --no-build
docker compose --env-file ./server.env ps
curl -fsS http://127.0.0.1:8019/healthz
```

## 账号和反向代理

- 仅当前配置的管理员可登录。更名保留历史管理员及其数据，停用原账号与旧会话。与普通用户名冲突时启动失败，请另选名称。管理员密码至少 8 位，禁止示例值。会话密钥留空自动生成，自定义至少 32 字节。限流次数与窗口均须为正整数。
- 直连设 LUCKY_RANDOM_TRUST_PROXY=0。使用反代时只信任应用实际看到的代理来源。将 LUCKY_RANDOM_TRUSTED_PROXIES 设为逗号分隔的代理 IP 或网络地址 CIDR。留空仅信任回环地址，Docker 网关需明确列入。禁止通配符和全网段。
- LUCKY_RANDOM_CLIENT_IP_HEADER 默认 x-forwarded-for，从右向左跳过可信代理。也可选 x-real-ip 或 cf-connecting-ip，仅在入口会校验来源并重写对应头时启用。只读取所选头。使用容器默认命令或显式传入 --no-proxy-headers，避免 Uvicorn 重复解析。上线时核对不同访客的审计地址与限流是否独立。
- 选号依赖 JavaScript。历史页及管理员名单使用 page 翻页。请求体上限 64 KiB。

## 开发验收

安装依赖后执行 `python -B -m unittest discover -s tests -v`。从源码构建可用 `docker build -t lucky-number:local .`。运行数据只放在挂载目录，备份时停机并完整保留该目录及配置文件。
