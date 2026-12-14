<p align="center">
  <img src="docs/cover.svg" width="100%" alt="Lucky Number · AI 幸运猜数字">
</p>

<p align="center">
  <a href="https://github.com/ohbaby30/lucky-number/releases/latest"><img alt="最新正式版" src="https://img.shields.io/github/v/release/ohbaby30/lucky-number?label=Release&amp;color=2463eb&amp;style=flat-square"></a>
  <a href="https://github.com/ohbaby30/lucky-number/actions/workflows/docker-publish.yml"><img alt="镜像构建状态" src="https://img.shields.io/github/actions/workflow/status/ohbaby30/lucky-number/docker-publish.yml?branch=main&amp;label=Build&amp;style=flat-square"></a>
  <a href="https://github.com/ohbaby30/lucky-number/pkgs/container/lucky-number"><img alt="Linux AMD64 和 ARM64" src="https://img.shields.io/badge/Linux-AMD64%20%2F%20ARM64-0f766e?style=flat-square"></a>
</p>

<h1 align="center">AI 幸运猜数字</h1>

<p align="center">
  <strong>选好玩法，轻点一次，让号码逐个揭晓。</strong><br>
  快乐8 · 双色球 · 大乐透
</p>

<p align="center">
  <a href="#玩法">玩法</a>　·　
  <a href="#快速部署">快速部署</a>　·　
  <a href="#配置与运维">配置与运维</a>　·　
  <a href="#开发者指南">开发者指南</a>
</p>

Lucky Number 是一款适合手机使用的自托管随机选号应用。打开页面就能抽取号码，登录后可以回看最近 10 天的结果，按彩种导出 CSV。整套服务运行在一个容器里，账号与历史保存在本机 SQLite 数据库中。

## 玩法

| 彩种 | 选号规则 | 示例号码 |
| :--- | :--- | :--- |
| **快乐8** | 01–80 任选 5 至 11 个，默认 11 个 | `03 08 21 46 72` |
| **双色球** | 红球 01–33 选 6 个，蓝球 01–16 选 1 个 | 🔴 `03 08 11 19 26 32`　🔵 `06` |
| **大乐透** | 前区 01–35 选 5 个，后区 01–12 选 2 个 | 前 `02 09 16 24 35`　后 `05 11` |

**每一组都独立生成。** 服务端通过 Python `secrets.SystemRandom` 从各号码池中无放回抽样，再校验数量、范围和重复值。同一区内不会重号，不同轮次可以出现相同结果。历史记录只供回看，不参与选号或开奖预测。

### 从一次选号到一份记录

- **游客**可直接选号，无法调阅历史。系统保留游客号码与来源 IP 供管理员审计。
- **注册用户**可以查看、导出和删除自己的记录。历史每页 50 条，导出覆盖当前筛选范围内的所有页面。
- **管理员**可以查看注册名单，管理用户与游客的选号记录。仅当前配置的管理员账号有效。

记录可见窗口为 240 小时，过期数据由启动任务和每小时清理任务移除。普通账号超过 365 天未活跃会自动清理，管理员不受此限制。

## 快速部署

准备一台安装了 Docker 和 Compose 插件的 Linux 主机。镜像支持 **AMD64 / ARM64**，无需在服务器安装 Python 或编译源码。

### 1. 准备目录

在新目录中下载 Compose 和配置模板。

```bash
mkdir lucky-number && cd lucky-number
curl -fL https://raw.githubusercontent.com/ohbaby30/lucky-number/main/docker-compose.yml -o docker-compose.yml
curl -fL https://raw.githubusercontent.com/ohbaby30/lucky-number/main/.env.example -o .env.example
cp -n .env.example .env
chmod 600 .env
mkdir -p data
chown 1000:1000 data
vi .env
```

为 `LUCKY_RANDOM_ADMIN_PASSWORD` 填入独立强密码，按需修改 `LUCKY_RANDOM_ADMIN_USERNAME`。密码含有 `$` 或 `#` 时建议用单引号包裹。容器以 UID/GID 1000 运行，请确保它能读写数据目录。

### 2. 启动服务

在部署目录执行以下命令。Compose 会自动读取同目录的 `.env`。

```bash
docker compose config --quiet
docker compose pull
docker compose up -d --wait
curl -fsS http://127.0.0.1:8019/healthz
```

收到 `{"status":"ok"}` 表示服务和数据库检查通过。默认入口为 [http://127.0.0.1:8019](http://127.0.0.1:8019)，仅宿主机可访问。对外提供服务时可在前面接入 HTTPS 反向代理。

### 3. 日常维护

| 操作 | 命令 |
| :--- | :--- |
| 查看状态 | `docker compose ps` |
| 查看最近日志 | `docker compose logs --tail=100 lucky-random` |
| 拉取并切换镜像 | `docker compose pull && docker compose up -d --wait` |
| 应用配置变动 | `docker compose up -d --wait` |
| 暂停服务 | `docker compose stop` |

## 配置与运维

```text
lucky-number/
├── docker-compose.yml    服务定义
├── .env                  本机配置与管理员凭据
└── data/                 SQLite 数据库与自动生成的会话密钥
```

完整参数见 [配置模板](.env.example)。宿主机已导出的同名环境变量优先于 `.env`。

| 配置项 | 默认值 | 作用 |
| :--- | :--- | :--- |
| `LUCKY_NUMBER_TAG` | `latest` | 跟随稳定版，也可指定 [正式版本标签](https://github.com/ohbaby30/lucky-number/releases) |
| `BIND_ADDRESS` / `PORT` | `127.0.0.1` / `8019` | 宿主机监听地址与端口 |
| `LUCKY_RANDOM_COOKIE_SECURE` | `0` | 全站使用 HTTPS 后设为 `1` |
| `LUCKY_RANDOM_SESSION_SECRET` | 自动生成 | 自定义时至少 32 字节，轮换后需重新登录 |
| `LUCKY_RANDOM_PRIMARY_RATE_LIMIT` | `6` | 每个彩种的选号次数上限，同时按来源 IP 和已登录账号计数 |
| `LUCKY_RANDOM_AUTH_RATE_LIMIT` | `10` | 登录与注册按来源 IP 分开计数 |
| `LUCKY_RANDOM_RATE_WINDOW_SECONDS` | `60` | 限流窗口，单位为秒 |

<details>
<summary><strong>反向代理与访客地址</strong></summary>

直连时设置 `LUCKY_RANDOM_TRUST_PROXY=0`。使用反代时设置为 `1`，并配置以下两项。

- `LUCKY_RANDOM_TRUSTED_PROXIES` 填写应用实际看到的可信代理 IP 或 CIDR，多个值用逗号分隔。留空只信任回环地址。容器看到的地址可能是 Docker 网关。
- `LUCKY_RANDOM_CLIENT_IP_HEADER` 默认使用 `x-forwarded-for`，从右向左跳过可信代理。也支持 `x-real-ip` 和 `cf-connecting-ip`。仅选择入口已校验并重写的请求头，确保同名头合并为一个。

上线后核对不同访客的审计地址与限流是否独立。

</details>

<details>
<summary><strong>备份、恢复与管理员变更</strong></summary>

停机后成套备份 `docker-compose.yml`、`.env` 和完整 `data/`，包括隐藏文件和 SQLite 日志。备份包含凭据，请限制访问权限。恢复时使用配套的镜像版本、配置和数据，并检查 UID 1000 的读写权限。

变更管理员用户名会停用原管理员及其旧会话，原数据保留。新名称与普通账号冲突时，应用拒绝启动。

</details>

## 开发者指南

应用由 FastAPI、Jinja2、原生 JavaScript 和 SQLite WAL 构成，采用单实例部署。前端无需构建，选号交互需要启用 JavaScript。

<details>
<summary><strong>HTTP 接口与访问范围</strong></summary>

| 方法 | 路径 | 说明 |
| :--- | :--- | :--- |
| GET | `/?lottery=kl8&count=7` | 首页，支持 `kl8`、`ssq`、`dlt` |
| GET | `/healthz` | 服务与数据库健康状态 |
| GET | `/api/csrf` | 获取当前会话的 CSRF 令牌 |
| POST | `/api/recommendation` | 请求一组号码，仅快乐8接受自定义数量 |
| GET | `/api/history?page=1` | 当前账号有权查看的记录，可传 `lottery` 筛选 |
| GET | `/api/history/export` | 按账号权限和筛选条件流式导出 CSV |
| POST | `/api/history/delete` | 按 `record_id` 删除有权限操作的记录 |

POST 请求需要保留会话 Cookie，并通过 `X-CSRF-Token` 或表单字段 `csrf_token` 提交令牌。请求体上限为 64 KiB。游客选号返回 `saved: false`，表示没有个人历史记录。

</details>

<details>
<summary><strong>本地运行与测试</strong></summary>

使用 Python 3.11，在仓库根目录执行。直接运行 Uvicorn 时通过环境变量传入配置。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -B -m unittest discover -s tests -v
.venv/bin/uvicorn app:app --no-proxy-headers --host 127.0.0.1 --port 8019
```

GitHub Actions 先执行冒烟测试与配置检查，再构建双架构镜像。主分支发布到 `edge`，最高正式版本同步到 `latest`。

</details>
