// secrets.h 模板 — 复制为 secrets.h 后填入真实值。secrets.h 已被 .gitignore 排除,
// 真实密钥绝不入库(仓库规则)。缺失时编译报错, 防止误提交占位符上线。
#pragma once

// 目标 WiFi 的 SSID 与密码(用户提供, 只在这一个文件里出现)
#define SECRET_WIFI_SSID "FAST_0C74"
#define SECRET_WIFI_PASS "fill-me"

// 控制通道共享密钥(必须与 ECS 侧 /etc/esp32-bucket-adapter.env 的
// ESP32_CTRL_SECRET 一致)
#define SECRET_CTRL_KEY "fill-me"