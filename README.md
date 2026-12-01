# pokemon-psbot

独立自包含的 **宝可梦 Showdown 对战插件 + 混合神经网络战术引擎**（适配 [Ren-bot](https://github.com/OKALLRIGHT1/Ren-bot)）。

## 目录结构

```text
pokemon-psbot/
├── pokemon_battle/              # 单目录自包含插件（直接放进 Ren-bot/plugins/ 即可）
│   ├── config.json              # 插件配置与权限声明
│   ├── plugin.py                # 插件入口
│   ├── bridge.py                # Showdown 本地 1v1 & 官服天梯桥接器
│   ├── commentator.py           # Live2D 实时大模型解说
│   ├── webui.py                 # 独立战术指挥台 WebUI 服务
│   ├── static/index.html        # 战术指挥台前端页面
│   ├── tactics.py               # 战术评估兼容出口
│   └── pokemon_ai_engine/       # 内置战术评分 + PyTorch/NumPy 策略价值网络引擎
└── tests/
    └── test_pokemon_battle_plugin.py
```

## 安装到 Ren-bot

1. 将本仓库中的 `pokemon_battle/` 目录直接复制到主程序 `plugins/pokemon_battle/`（**主程序根目录零文件侵入**）。
2. 重启主程序后在插件管理中启用「宝可梦对战」，或在聊天中发送 `/宝可梦` 启动。

## 运行测试

```bash
python -m pytest tests/test_pokemon_battle_plugin.py -q
```
