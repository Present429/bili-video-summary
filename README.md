# B 站视频总结插件

我做这个插件是为了看长视频和多 P 课程：把 B 站链接和想看的时间段发给 Codex，它先找字幕，再根据实际内容做笔记。只想看简介或评论时，可以只读对应的内容，不用先把整条视频跑一遍。

## 可以怎么用

- 「只给我这条视频的简介，不转写。」
- 「看第 2 P 的 05:30 到 12:00，总结讲了什么，关键地方带时间戳。」
- 「列一下这个合集，看看哪些分 P 已有本地转写。」
- 「看下评论里有没有人说到安装报错，给我原话和链接。」

有字幕就优先用字幕；没有字幕时，可以转写选中的音频。也能按需抽取指定时刻的画面、查本机已有的转写，或者只查看公开评论。插件提供带时间戳的原文，整理和总结由你正在使用的助手完成。插件本身不调用另一套大模型 API，也不会用标题或评论冒充视频正文。

## 本机安装

需要 Git、Python（建议 3.11 或 3.12）和支持本地 STDIO MCP 的客户端。普通 ChatGPT 网页不能直接启动这份本机服务。

```text
git clone https://github.com/Present429/bili-video-summary.git
cd bili-video-summary
python configure.py --install
```

脚本会把 Python 依赖装进仓库里的 `.local/`，生成本机的 `settings.json` 和 `.mcp.json`。这些文件里有电脑路径，不用提交。日常使用从 `.mcp.json` 复制启动命令和参数即可。使用 Codex CLI 时，例如在 Windows PowerShell 里：

```powershell
$python = (Get-Command python).Source
$server = (Resolve-Path .\server.py).Path
codex mcp add bili_video --env PYTHONUTF8=1 -- $python $server
codex mcp list
```

也可以在支持本地 MCP 的桌面客户端中新增 STDIO 服务：命令填 Python 的绝对路径，参数只填这个仓库里 `server.py` 的绝对路径。重启或刷新工具列表后，先调用 `health`。仓库也保留了给兼容本地插件使用的清单和 `skills/bili-video/SKILL.md`。直接登记 MCP 的客户端未必会自动加载这份 Skill。[Codex MCP 配置说明](https://developers.openai.com/codex/mcp/)

不接助手也可以从命令行查简介或列分 P：

```text
python skills/bili-video/scripts/read_video.py --doctor
python skills/bili-video/scripts/read_video.py "https://www.bilibili.com/video/替换成实际BV号" --read-description
python skills/bili-video/scripts/read_video.py "https://www.bilibili.com/video/替换成实际BV号" --list-parts
```

## 转写和隐私

| 方式 | 数据去哪儿 |
| --- | --- |
| 平台字幕 | 从 B 站读取已有字幕；这一步不上传音频。 |
| 必剪在线转写（默认无字幕时的后备方式） | 会把待转写的公开音频或选中的片段发给必剪在线服务。是否可用取决于平台接口，不保证所有视频都能转写。 |
| 本机 Whisper | 安装时加 `--whisper`，并明确选择 `local`（命令行用 `--engine local`）。首次需下载模型；转写阶段在本机跑，不把音频交给必剪。视频源仍需从 B 站读取。 |

公开内容通常不需要给插件登录凭据。固定的 MCP 工具不从浏览器读取 Cookie，也不绕过登录限制、付费限制或验证码。普通转写和任务结果保存在本机 `.local/`；CLI 自己写出的笔记、缓存和音视频不跟仓库走。使用时请遵守平台规则，只处理你有权处理的内容。

## 开发与致谢

```text
python -m unittest discover -s tests
python tests/smoke_runtime.py
```

冒烟测试使用合成音频，检查指定片段的截取和真实 STDIO 启动，不会下载视频。项目非 B 站或必剪官方工具。必剪协议实现参考 [JefferyHcool/BiliNote](https://github.com/JefferyHcool/BiliNote)，对应上游 MIT 声明见 [第三方声明](THIRD_PARTY_NOTICES.md)。该声明不改变本仓库其他代码的授权范围。
