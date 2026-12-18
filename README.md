# Trusted iOS Sources

面向 **AltStore、SideStore、LiveContainer** 的开源 IPA 订阅源。只收录白名单中项目的官方 GitHub Release，不使用镜像、重签名包或第三方修改包。

## 订阅地址

```
https://raw.githubusercontent.com/sleepingzhao/sideload-sources/main/source.json
```

## 添加订阅

**SideStore**

```
sidestore://source?url=https%3A%2F%2Fraw.githubusercontent.com%2Fsleepingzhao%2Fsideload-sources%2Fmain%2Fsource.json
```

也可以打开 SideStore → Sources → `+` → 粘贴订阅地址。

**AltStore**

打开 AltStore → Browse → Sources → `+` → 粘贴订阅地址。

**LiveContainer**

```
livecontainer://sources?url=https%3A%2F%2Fraw.githubusercontent.com%2Fsleepingzhao%2Fsideload-sources%2Fmain%2Fsource.json
```

也可以打开 LiveContainer → Sources → `+` → Add Manual → 粘贴订阅地址。LiveContainer 的独立版本需要 SideStore 0.6.2+ 或 AltStore 2.2.1+ 才能安装应用。

## 收录应用

| 应用 | 仓库 | 分类 |
| --- | --- | --- |
| SideStore | [SideStore/SideStore](https://github.com/SideStore/SideStore) | 工具 |
| LiveContainer | [LiveContainer/LiveContainer](https://github.com/LiveContainer/LiveContainer) | 工具 |
| CarWithin | [xmz28/CarWithin](https://github.com/xmz28/CarWithin) | 工具 |
| UTM | [utmapp/UTM](https://github.com/utmapp/UTM) | 工具 |
| iTorrent | [XITRIX/iTorrent](https://github.com/XITRIX/iTorrent) | 工具 |
| Feather | [khcrysalis/Feather](https://github.com/khcrysalis/Feather) | 工具 |
| Delta | [rileytestut/Delta](https://github.com/rileytestut/Delta) | 游戏 |
| Provenance | [Provenance-Emu/Provenance](https://github.com/Provenance-Emu/Provenance) | 游戏 |
| PPSSPP | [hrydgard/ppsspp](https://github.com/hrydgard/ppsspp) | 游戏 |
| iSH | [ish-app/ish](https://github.com/ish-app/ish) | 开发 |
| Yattee | [yattee/yattee](https://github.com/yattee/yattee) | 娱乐 |
| Spotube | [KRTirtho/spotube](https://github.com/KRTirtho/spotube) | 娱乐 |
| StikDebug | [StikDebug/StikDebug](https://github.com/StikDebug/StikDebug) | 开发 |

## 更新与安全策略

`scripts/update.py` 每天通过 GitHub API 检查更新：

- 逐个仓库选择**最新的稳定 Release**，忽略 Draft、Pre-release，以及标签或标题中包含 alpha、beta、nightly、rc、preview 等字样的版本；标题包含 `DO NOT USE` 的版本也会被跳过。
- 只使用 Release 中的官方 `.ipa` 资产。若最新稳定版没有匹配的 IPA，会向前查找最近一个包含 IPA 的稳定版。
- 从 IPA 本身读取名称、Bundle ID、版本号、构建号、最低系统版本、图标、隐私权限和代码签名 entitlements，不手工编造元数据。
- 记录每个 IPA 的 SHA-256 到 `checksums.json`。若同一个 Release 里已发布的版本（版本号 + 构建号）的 SHA-256 发生变化，该应用**停止更新并保留上次可用条目**，同时工作流失败告警；作者发布新 Release 但仍沿用相同版本号时，按正常更新处理。
- 日常检查优先使用 Release 资产自带的 SHA-256 digest；没有 digest 的资产则记录 GitHub 资产 ID、更新时间与大小，只有资产变化时才重新下载。下载遇到 403/429/5xx 或网络错误会自动重试，有 `GITHUB_TOKEN` 时优先通过 GitHub API 下载并在失败时回退到浏览器地址。
- 没有官方 IPA 的项目会被跳过，原因写入 `checksums.json` 的 `skipped` 字段；如果之前已有可用条目，会保留上次的官方版本而不是直接删除。
- 订阅地址通过 `raw.githubusercontent.com` 提供，不需要 GitHub Pages、后端或数据库。

图标优先从 IPA 中提取；若 IPA 内没有可用图标，则依次尝试 App Store 官方图标和 GitHub 头像。

## 自动更新

- 工作流：`.github/workflows/update.yml`
- 定时：每天 03:23 UTC
- 手动：Actions → Update source → Run workflow
- 有变化时自动提交并推送到 `main`
- 权限仅为 `contents: write`

## 增删应用

编辑 [`apps.yaml`](apps.yaml) 后运行脚本或手动触发工作流。

```yaml
apps:
  - repo: owner/repo          # 必填，GitHub 仓库
    slug: repo-slug           # 必填，图标文件名，小写字母/数字/连字符
    name: App Name            # 可选，显示名称
    developer: Author         # 可选，默认使用仓库所有者
    subtitle: Short tagline   # 可选
    category: utilities       # developer | entertainment | games | lifestyle |
                              # other | photo-video | social | utilities
    asset: "App-*.ipa"        # 可选，IPA 资产的 fnmatch 模式；
                              # Release 有多个 IPA 时必须指定
    icon: https://.../icon.png # 可选，官方方形图标 URL
```

删除条目后，下一次运行会同时移除对应应用、图标和校验记录。

## 本地运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
GITHUB_TOKEN="$(gh auth token)" python scripts/update.py
```

未设置 `GITHUB_TOKEN` 时使用匿名 GitHub API（每小时 60 次），容易触发限流。

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `apps.yaml` | 应用白名单与订阅源信息 |
| `source.json` | 生成的订阅文件 |
| `checksums.json` | 已发布版本的 SHA-256、大小及跳过原因 |
| `scripts/update.py` | 订阅源生成脚本 |
| `icons/` | 从官方 IPA 或官方渠道获取的应用图标 |
| `.github/workflows/update.yml` | 每日检查与自动提交 |

## 免责声明

本项目仅聚合各项目官方 Release 的元数据与下载地址，应用版权归各自作者所有。所有 IPA 均来自原作者仓库；安装仍需要你自己的签名证书。请自行确认所在地区的法律法规与应用许可。
