# deploy/ — 运行时部署配置（纳入版本管理）

2026-12-10 起将沙箱内 `/tmp/dsh/` 下的运行时配置纳入 git 监管，
防止 nginx 配置等被回退/覆盖后无版本可查（此前发生过 19:00 配置回退事故）。

| 文件 | 用途 | 运行时实际位置 |
|------|------|----------------|
| `nginx_runtime.conf` | 8787 入口反代完整配置（WAF 绕行 + 决策台 API 白名单 + sub_filter 改写） | `/tmp/dsh/nginx_runtime.conf` |
| `start_all.sh` | 沙箱幂等启动脚本（决策台 8788 / HARNESS 3080 / 转发层 8790 / nginx 8787） | `/tmp/dsh/start_all.sh` |
| `hist_fwd.py` | session.history WAF 绕过转发层（8790） | `/tmp/dsh/hist_fwd.py` |

## 文档索引

| 文档 | 内容 | 何时看 |
|------|------|--------|
| `开发注意事项.md` | 快速核对清单（改代码/nginx/排查/进程/备份，每次操作前过一遍） | **每次改代码或排查前** |
| `项目踩坑总记录.md` | 全部返工史 A~L 十二类问题（每项：现象→根因→为什么没一次改好→防复发规则） | 遇到似曾相识的问题时 |
| `踩坑记录-外网链路排查-2026-12-12.md` | 手机端 403 五轮排查的技术细节（WAF/信任门/缓存键/通道） | 外网访问异常时 |
| `环境迁移部署清单.md` | 换环境部署：clone 私有仓 + Release 数据快照 + 依赖重装 + 自检清单 | 迁移/重建环境时 |

配套 skill：`~/.codebuddy/skills/dshquant-ops/SKILL.md`（与《开发注意事项》同源的自动加载版操作规范）。

**同步规则**：修改 `/tmp/dsh/` 下任一文件后，必须同步拷贝回本目录并提交版本：

```bash
cp /tmp/dsh/nginx_runtime.conf deploy/nginx_runtime.conf
git add -A && git commit -m "更新 nginx 运行时配置: <原因>"
```

**恢复方法**（配置被回退时）：

```bash
cp deploy/nginx_runtime.conf /tmp/dsh/nginx_runtime.conf
bash deploy/start_all.sh
```
