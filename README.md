# Gemini 娘 桌面萌宠

基于 [Gender Swap AI · Gemini 娘角色档案](https://genderswapai.com/zh-CN/ai-gijinka/gemini) 设定的桌面宠物，支持 **Q 版（默认） / 标准立绘版** 双形态切换。

## 运行效果预览

![Gemini 娘双形态互动与骨骼漫步/贴边预览](preview/images/preview-pet-modes.png)

| 角色档案与设定 | Q 版表情动作图鉴 |
| :---: | :---: |
| ![角色档案与设定](preview/images/preview-profile.png) | ![Q版表情动作图鉴](preview/images/preview-gallery.png) |

| 聊天模式 | Antigravity 实时对话 |
| :---: | :---: |
| ![聊天模式预览](preview/images/preview-chat-mode.png) | ![Antigravity 实时对话预览](preview/images/preview-chat-sync.png) |

| Antigravity 剩余额度看板 | 跟随应用联动启动 |
| :---: | :---: |
| ![Antigravity 剩余额度看板](preview/images/preview-quota.png) | ![跟随应用联动启动](preview/images/preview-app-follow.png) |

<details>
<summary>展开查看：自定义角色设定与设置</summary>

| 自定义角色设定 | 设置 |
| :---: | :---: |
| ![自定义角色设定](preview/images/preview-character-editor.png) | ![设置](preview/images/preview-settings.png) |

</details>

## 核心功能

- **双形态桌宠**：Q 版与标准立绘一键切换，自由漫步、贴边停靠。
- **节日换装**：支持自动感应春节、元宵、端午、七夕、中秋和圣诞，也可随时手动换装。
- **桌面互动**：摸头、拖拽、反重力悬浮等拟态反馈，附带好感度。
- **应用联动**：跟随 Antigravity、Antigravity CLI 与 Gemini 桌面端启动，自动唤醒桌宠。
- **Antigravity 额度查询**：一键呼出额度与重置时间，低余量提醒，可复制摘要。
- **Antigravity 双向同步**：自动跟随桌面端当前打开的对话，也可手动指定或直接新建，在气泡或聊天模式中发送消息并实时查看回复与图片。CLI 对话仅支持只读同步。
- **角色档案**：内置角色图鉴与档案，支持自定义角色设定。
- **聊天模式**：支持离线陪伴、Gemini 在线对话、历史会话、模型切换及 Antigravity 实时对话同步。

## 配置与清理

- **配置目录**：设置、角色档案与日志保存在 `%USERPROFILE%\.GeminiDesktopPet`；个人 API Key 仅存本地，请勿分享配置文件。
- **一键清理**：发布包附带 `CleanConfig.exe`；源码运行可用 `python clean_config.py`，加 `-y` 免确认。

## 问题反馈

遇到闪退、联动失效、额度读取失败或更新报错，请到 [GitHub Issues](https://github.com/xiaoxindada/GeminiDesktopPet/issues) 反馈：

1. 在 **设置 → 日志与排查** 或右键菜单开启运行日志，复现一次问题。
2. 提交前先脱敏个人路径、账号与凭据等敏感信息。

## 开发与打包

本地开发、IDE 配置与打包详见 [BUILD.md](BUILD.md)。

> 角色设定、素材来源与开源协议见 [CREDITS.md](CREDITS.md) 与 [LICENSE](LICENSE)。
