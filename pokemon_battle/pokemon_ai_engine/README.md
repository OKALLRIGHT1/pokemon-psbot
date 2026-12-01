# Pokemon AI Engine (Hybrid Exact-Calc + PyTorch Policy/Value Net)

独立可维护的宝可梦 Gen 9 National Dex 对战决策代码库，与 Live2D 宿主完全解耦，可直接独立开发、抓取 PS 官网高分战报、训练 PyTorch 策略/价值神经网络，并被 `plugins/pokemon_battle` 直接调用。

## 目录结构

```text
pokemon_ai_engine/
├── dex_db.py           # 本地 Showdown Dex 导出与快速查询（图鉴/招式/克制/Mega 特性/天气体系）
├── tactics.py          # 精算规则 + 神经网络混合决策评估器（Hybrid Evaluator）
├── ml/
│   ├── ps_replay_fetcher.py  # PS 官网高分段战报抓取器 (replay.pokemonshowdown.com)
│   ├── features.py           # 训练/推理 100% 同源的状态与候选动作特征工程
│   ├── replay_parser.py      # 战报协议逐回合重建与数据集构建 (.npz)
│   ├── model.py              # PyTorch 候选注意力策略/价值网络 (BattlePolicyValueNet)
│   ├── train.py              # GPU/CPU 训练与评估管线
│   └── inference.py          # 毫秒级推理封装 (NeuralBattleAdvisor)
├── data/               # 抓取的高分战报、Dex 缓存与训练数据集
└── checkpoints/        # 训练产出的 .pt 权重与评估报告
```

## 常用命令

```bash
# 1. 从 PS 官网抓取高分 Gen9 National Dex 战报（例如 400 场 1500+ ELO）
python -m pokemon_ai_engine.ml.ps_replay_fetcher --format gen9nationaldex --min-rating 1500 --limit 400

# 2. 解析战报并生成特征数据集
python -m pokemon_ai_engine.ml.replay_parser --project-dir "D:\Desktop\乱七八糟\小巧思\宝可梦"

# 3. 在 RTX 4060 GPU 上训练策略+价值神经网络
python -m pokemon_ai_engine.ml.train --epochs 25 --batch-size 256
```
