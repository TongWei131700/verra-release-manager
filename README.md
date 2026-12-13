# Verra 发布管理

独立的发布运维台，支持本机模式与 HTTPS 托管模式。首个项目是欧婚纪 2.0，继续使用现有 GitHub CI、生产 SSH 运维账号、隔离的 2.0 服务和 PostgreSQL 运行账号。

## 打开面板

在仓库目录运行 `python3 release_manager.py`，访问 [本机发布管理](http://127.0.0.1:3050)。面板只监听回环地址。先复制 `projects.example.json` 为 `projects.local.json` 并填写项目配置；该文件由 Git 忽略。程序读取本地配置，本机须可以无交互 SSH 到 `verra-production`，且该运维账号须有现有 sudo 权限。SSH 密钥继续由本机保管。公开业务仓库可直接读取 CI，私有项目可通过运行环境提供只读的 `VERRA_GITHUB_TOKEN`。

## HTTPS 托管

在服务器上使用 `--public-origin https://example.com --base-path /release-manager` 启动。后台仍只监听回环地址。由 HTTPS 反向代理转发完整路径，并限制登录请求频率。业务仓库管理员验证前，生产状态、分支、审批和操作接口均不可访问。会话 Cookie 限制在管理路径下，启用 Secure、HttpOnly 和 SameSite。GitHub 令牌只进入进程内存。

服务器与业务应用部署在同一机器时，使用本机配置中的 `transport: "local"` 和业务仓库 checkout。该模式使用现有运维身份运行发布适配器，不复制 SSH 私钥。生产配置继续由 Git 忽略。仅在已有受控运维服务的可信站点启用该模式。

## 通过 GitHub Actions 发布 2.0

在业务仓库的 **Actions → 部署 Verra Voile 2.0** 中选择 `main` 并运行工作流。发布入口使用 GitHub 签发的临时工作流身份，只接受业务仓库所有者从 `main` 手动发起的指定工作流。

生产服务会再次核对提交仍是 `main` 且两套 CI 已通过，然后构建并验收候选版本、切换线上版本。线上验收失败会恢复上一版本。工作流等待并报告实际部署结果。这个入口只在托管的 2.0 本地传输项目启用。生产 Python 需要 `cryptography`（Ubuntu 系统包 `python3-cryptography`）。

## 分支、审批与发布

1. 为业务分支创建面向 main 的 PR。面板选择该分支后显示 PR、文件和改动行数，以及 GitHub 上查看 diff 与审批的入口。
2. 由有写入权限的业务仓库审阅者审查并审批当前提交。只有仓库管理员能发布。审批人与 PR 作者须不同，未解决的变更请求会阻止发布。更新提交后需要重新审批。
3. 审批后把 PR 合入 main，等默认路径与 `/verravoile` 的 CI 均通过。在本机面板构建候选版本。
4. 管理员点击「发布线上」开始 5% 放量，再手动推进 **25% → 50% → 全量发布**。每档至少观察 20 个候选请求，出现候选上游 5xx 时停止推进。可暂停至 0%。
5. 从已部署构建中选择目标并回滚。存在候选时，选择当前线上版本也可取消未完成的发布。

## 配置 GitHub 登录

1. 在 GitHub 注册仅供本账号安装的 **GitHub App**，填写管理器的首页地址和回调地址。生产回调地址为 `https://www.europewedding.cn/verravoile-release/auth/github/callback`。本机模式可另外配置 `http://127.0.0.1:3050/auth/github/callback`。
2. 禁用 Webhook。仓库权限只需 **Metadata、Pull requests、Actions** 读取权限。把 App 仅安装到用于发布的业务仓库 `TongWei131700/verra-voile-v2-frontend`。
3. 为发布管理器服务设置 `VERRA_GITHUB_APP_CLIENT_ID` 和 `VERRA_GITHUB_APP_CLIENT_SECRET`，然后重启发布管理器。生产部署将密钥放在仅服务可读取的环境文件里。反向代理应避免把登录回调的查询字符串记入访问日志。
4. 打开面板并点击「使用 GitHub 登录」。生产入口仍要求登录账号具有业务仓库管理员权限。登录不改变 PR 审批与放量要求。

GitHub App 签发的用户令牌只保存在管理器服务内存里，会话最多八小时。GitHub 密码和二次验证码只在 GitHub 页面输入。GitHub App 尚未配置时，页面保留原有的管理员令牌验证作为备用；日常的 Actions 发布无需该页面或个人令牌。

## 运行边界

- 首次实际放量时才启用 2.0 路径的 Nginx 分流，按访客 IP 稳定分配当前档位。共用 IP 的访客可能进入同一组，比例按身份哈希分桶，不保证短时请求精确等于设定比例。候选不可用时，上游连接错误和 502/503/504 可回退到稳定服务。
- Next.js 带哈希的静态文件在已部署版本之间并存，旧页面可继续加载原资源。新版本若复用同一路径却内容不同，拒绝切换，避免交叉加载。
- 兼容性迁移须先由现有数据库发布流程执行。发布和回滚均检查目标版本所需迁移；数据和数据库迁移不会随应用回滚。
- 本机控制台使用现有运维身份，通过主机校验、同源校验和 CSRF 令牌限制操作。这个版本面向已有 SSH 运维权限且在 GitHub 业务仓库拥有管理员权限的人员。本机模式只适用于回环地址；线上入口使用上述 HTTPS 托管模式。
- 首个项目适配器固定 2.0 的服务名、路径和端口。新项目需单独实现适配器并验证服务边界，不能只复制配置项。

## 验证

`python3 -m unittest discover -s tests -v`。运行前请保留生产现有版本与回滚点；先用隔离的 Nginx 实例和模拟上游验证各档，再在真实候选版本上进行放量。

## Docker 发布准备

应用仓库的 `image-only` 工作流会验收并推送 GHCR 私有包 `verra-voile-v2-production`。选择 `docker` 才会提交生产部署请求。生产支持原有 `systemd` 发布至首次切换，Docker 上线后由镜像发布与回滚入口接管。

- 安装 Docker Engine 和支持 `env_file.format: raw` 的 Compose 2.30 或更新版本。确认宿主机回环端口 3103、3104 可供 2.0 使用。
- 生产 Docker 工作流通过 OIDC 验证后提供本次任务的 Actions 产物只读令牌。服务器校验密文摘要，使用本机 root 持有的私钥解密镜像，再载入 Docker。使用生产机仅管理员可读的 `/etc/verravoile-2/docker-runtime.env` 提供原业务数据库连接等设置，按 `KEY=value` 的原始格式配置。
- 发布服务使用 `production-compose.yml`，仅绑定回环地址。两个端口轮换，旧镜像的哈希静态资源和原 systemd 版本继续保留。部署回执包含提交与镜像摘要。
- 首次切换保留 `verravoile-2.service` 和它当前指向的版本至少七天。发布管理台可选择回滚到上一镜像或原 systemd 版本。新镜像启动时，当前线上目标继续服务。
