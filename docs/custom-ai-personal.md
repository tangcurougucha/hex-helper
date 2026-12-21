# 个人自用版：自定义 AI API

本分支（`custom-ai-personal`）为个人自用改造，备份分支为 `backup/before-custom-ai`。

## 行为变化

- 默认启用个人版（`HEX_PERSONAL_CUSTOM_AI=1`）：原版登录、积分/算力、强制更新门禁全部失效，本地 OCR、去偏大数据评分、敌我阵容与常规/反制出装、战报卡功能照常放行。残留的登录/充值入口会跳转到「设置与诊断」页，不弹登录窗。
- 自动/增量代码更新默认禁用（启动检查、手动检查、更新弹窗三处均拦截），防止整包覆盖本地改动；数据表同步（`start_async_sync`）不受影响。如需更新，手动 `git pull` 后自行合并。
- 设 `HEX_PERSONAL_CUSTOM_AI=0` 可恢复原版商业门禁做对比。

## 配置

在「设置与诊断 → 自定义 AI API」填写，或直接编辑仓库根目录 / 数据目录下的 `custom_ai_config.json`（已加入 `.gitignore`，勿提交密钥）：

```json
{
  "enabled": true,
  "base_url": "https://api.example.com/v1",
  "api_key": "",
  "fast_model": "your-fast-model",
  "smart_model": "your-smart-model",
  "timeout_pick": 5.0,
  "timeout_review": 25.0
}
```

- `base_url` 兼容末尾带/不带 `/`、`/v1`，甚至完整 `.../chat/completions`；裸域名自动补 `/v1`，自定义前缀路径原样保留。
- 快模型用于海克斯三/四选一（`timeout_pick`，默认 5s）；强模型用于开局阵容分析、质变海克斯出装重算、赛后战报点评（`timeout_review`，默认 25s）。
- 请求复用原版 `build_high_snr_prompt_payload` 上下文（英雄、已拿海克斯、候选卡+本地评分/节奏标签、敌我阵容、敌方已出核心装）与 `ground_coach_advice` 落地校验，AI 推荐不会与本地数据打架。
- 未配置、超时、429/4xx/5xx、JSON 解析失败时自动切回本地去偏评分/出装，悬浮窗显示真实原因（HTTP 状态码/异常原文，API Key 脱敏）。
- 网络请求走 httpx 且 `trust_env=True`，默认尊重系统/环境代理；所有 HTTP 在后台线程执行，经 Qt Signal 回主线程刷新 UI。
- 「测试连接」发送 `max_tokens=64` 短请求，显示真实延迟与真实报错。
