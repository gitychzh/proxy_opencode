#include <Arduino.h>
#include <WiFi.h>
#include <esp_wifi.h>
#include <esp_event.h>
#include <Preferences.h>   // NVS 命名空间操作: 抹除旧固件存下的其他 WiFi 凭据
#include "secrets.h"       // 真实凭据(SSID/密码/控制密钥), 见 secrets.example.h; 本文件不入库

// egress-agent-esp32 固件 v5（线协议契约见 ../PROTOCOL.md，修改协议先改契约）
// 拓扑: MiFi 路由器开 AP 隔离，ESP32 只能主动外连适配器（反向隧道）。

// WiFi 配置：用户指定只连接 PREFERRED_SSID 一个网络, 其他备网已全部删除
struct WiFiNet { const char* ssid; const char* pass; };
static const char* PREFERRED_SSID = SECRET_WIFI_SSID;
static const char* PREFERRED_PASS  = SECRET_WIFI_PASS;
// 用户指示(2026-11-28): 其他连接全部删除, 设备只连 PREFERRED_SSID。
// 凭据存 RAM + NVS nvs.net 命名空间已抹: begin 不落盘, 开机也不会从 NVS 读出任何其他网络。
static const WiFiNet WIFI_LIST[] = {};       // 备网列表清空
static const int WIFI_COUNT = 0;
static int wifiIndex = -1;            // -1 = 当前连的是 PREFERRED_SSID
static String curSsid = "";
static uint32_t lastWifiScan = 0;
static volatile bool gWantPreferred = false;
#define PREFERRED_SCAN_MS 120000UL    // 已联网时每 2 分钟扫一次, 检测 PREFERRED_SSID 是否进入范围

IPAddress CTRL_HOST(115, 29, 231, 25);
constexpr uint16_t CTRL_PORT = 9999;
// 控制通道共享密钥：HELLO 首行携带，适配器不匹配即断开（v4，防公网扫描者冒充注册）。
// 适配器侧同名环境变量 ESP32_CTRL_SECRET；为空时适配器退回免鉴权（v3 兼容）。
static const char* CTRL_SECRET = SECRET_CTRL_KEY;

#define LED_PIN 8
#define MAX_TUNNELS 4
#define TUNNEL_STACK 8192
#define TUNNEL_IDLE_MS 20000UL
#define HEARTBEAT_MS 20000UL
#define TUNNEL_BUF 1024

static WiFiClient gCtrl;
static SemaphoreHandle_t gTunnelSlots;   // 隧道并发额度
static SemaphoreHandle_t gCtrlWriteMtx;  // 控制通道写互斥
static volatile int gActiveTunnels = 0;
static volatile uint32_t gTunnelTotal = 0;

// ---------- 串口/状态 ----------
void logf(const char *fmt, ...) {
  char buf[192];
  va_list ap;
  va_start(ap, fmt);
  vsnprintf(buf, sizeof(buf), fmt, ap);
  va_end(ap);
  Serial.println(buf);
}

// Arduino HAL 每次 esp_wifi_init(mode 切换) 都会把国家码重置回默认 01(仅 CH1-11),
// 必须在每次 mode(WIFI_STA) 之后重新设 CN/CH13, 否则 CH13 的 AP 关联不上.
static void applyCNReg() {
  wifi_country_t cty{};
  strncpy(cty.cc, "CN", 2);
  cty.schan = 1; cty.nchan = 13; cty.policy = WIFI_COUNTRY_POLICY_MANUAL;
  esp_wifi_set_country(&cty);
}



// ---------- WiFi ----------
// 同 SSID 多 AP 环境(不同 BSSID/不同网段, 有的没接 WAN): 枚举全部同名 AP,
// 按信号逐个指定 BSSID 连接, 连上后实测 ECS 控制端口可达才算成功, 不通换下一个.
struct ApInfo { uint8_t bssid[6]; int32_t channel; int32_t rssi; };
static ApInfo prefAps[6];
static int prefApCount = 0;

// ---- WiFi 事件回调: 打印断开 reason (2=认证失败 15=四次握手超时 17=关联过期...) ----
static void onWiFiEvent(void *arg, esp_event_base_t base, int32_t id, void *data) {
  if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
    wifi_event_sta_disconnected_t *d = (wifi_event_sta_disconnected_t *)data;
    char bss[18];
    snprintf(bss, sizeof(bss), "%02X:%02X:%02X:%02X:%02X:%02X",
             d->bssid[0], d->bssid[1], d->bssid[2], d->bssid[3], d->bssid[4], d->bssid[5]);
    logf("[evt] DISCONNECTED reason=%d rssi=%d bssid=%s ssid=%.32s",
         d->reason, d->rssi, bss, (const char *)d->ssid);
  } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_CONNECTED) {
    logf("[evt] CONNECTED");
  } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
    logf("[evt] GOT_IP");
  }
}

// ---- 一次性连通性诊断: 区分 LAN / 外网 / 目标端口, 6s 长超时排除弱信号慢 SYN ----
static void netProbe() {
  struct Probe { const char* tag; IPAddress ip; uint16_t port; };
  const Probe probes[] = {
    {"GW-http",   IPAddress(192, 168, 1, 1),  80},
    {"alidns-tcp",IPAddress(223, 5, 5, 5),    53},
    {"ctrl",      CTRL_HOST,                  CTRL_PORT},
  };
  for (const Probe &p : probes) {
    WiFiClient c;
    c.setTimeout(6000);
    bool ok = c.connect(p.ip, p.port);
    logf("[probe] %-10s %s:%u -> %s", p.tag, p.ip.toString().c_str(), p.port, ok ? "OK" : "FAIL");
    c.stop();
    delay(200);
  }
}

static bool ctrlReachable(uint32_t timeoutMs = 4000) {
  WiFiClient c;
  c.setTimeout(timeoutMs);
  bool ok = c.connect(CTRL_HOST, CTRL_PORT);
  c.stop();
  return ok;
}

bool tryConnectRaw(const char* ssid, const char* pass, int idx,
                   int32_t channel = 0, const uint8_t* bssid = nullptr,
                   uint32_t timeoutMs = 30000) {
  wifiIndex = idx;
    curSsid = ssid;
    WiFi.disconnect(true);
    delay(100);
    WiFi.mode(WIFI_STA);
      applyCNReg();
      WiFi.setAutoReconnect(true);
  WiFi.persistent(false);
  WiFi.setSleep(false);                // 关闭 modem-sleep, TCP 出站更即时
  esp_wifi_set_protocol(WIFI_IF_STA, WIFI_PROTOCOL_11B); // 弱信号现场(RSSI≈-80): 锁 11b 低速率换链路余量, AP 基本速率含 1/2/5.5/11 兼容
  WiFi.setTxPower(WIFI_POWER_19_5dBm); // 拉满发射功率(CN 法规上限), 抬双向链路预算
  delay(300);
  Serial.printf("[WiFi] 尝试连接 %s ...\n", ssid);
  if (bssid)
    WiFi.begin(ssid, pass, channel, bssid);
  else
    WiFi.begin(ssid, pass);
  uint32_t t0 = millis();
  uint32_t lastStat = 0;
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < timeoutMs) {
    delay(300);
    Serial.print(".");
    if (millis() - lastStat > 5000) {          // 每 5s 打印一次协议栈状态
      lastStat = millis();
      Serial.printf(" [st=%d]", WiFi.status());
    }
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf(" OK IP=%s RSSI=%d GW=%s\n", WiFi.localIP().toString().c_str(),
                  WiFi.RSSI(), WiFi.gatewayIP().toString().c_str());
    Serial.printf(" [boot] MAC=%s mask=%s dns=%s\n", WiFi.macAddress().c_str(),
                  WiFi.subnetMask().toString().c_str(),
                  WiFi.dnsIP().toString().c_str());
    return true;
  }
  // 状态码: 0=IDLE 1=NO_SSID_AVAIL 3=CONNECTED 4=CONNECT_FAILED(密码/认证/被MAC过滤) 6=DISCONNECTED
  Serial.printf(" 失败 [st=%d]\n", WiFi.status());
  return false;
}

// 连接 PREFERRED_SSID: 裸 begin, 全信道交给 core 挑信号最强的同名 AP
// (不钉 BSSID — 现场换路由后钉旧 MAC 只会连错; 同名多 AP 由 core 排序解决)
bool connectPreferred() {
  if (tryConnectRaw(PREFERRED_SSID, PREFERRED_PASS, -1, 0, nullptr, 15000)) {
    if (ctrlReachable(4000)) {
      Serial.printf("[WiFi] %s 在线 IP=%s, 控制端可达\n",
                    PREFERRED_SSID, WiFi.localIP().toString().c_str());
      return true;
    }
    Serial.println("[WiFi] 已连上但控制端不可达, 保持连接(网关侧重试)");
    return true;
  }
  return false;
}

// 设备只连 PREFERRED_SSID: 无备网, 连不上就保持闪烁重试, 直到它进入可用信号范围
void connectWiFi() {
  if (connectPreferred()) return;
  Serial.println("[WiFi] PREFERRED_SSID 连接失败，进入自动重连循环");
}

void checkWifiFallback() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.println("[WiFi] 网络断开, 重试 PREFERRED_SSID ...");
  connectPreferred();
}

// ---------- 控制通道写（多任务安全） ----------
void ctrlSend(const String &line) {
  if (!gCtrl.connected()) return;
  xSemaphoreTake(gCtrlWriteMtx, portMAX_DELAY);
  gCtrl.print(line);
  gCtrl.flush();
  xSemaphoreGive(gCtrlWriteMtx);
}

// ---------- 带超时读一行 ----------
bool readLine(WiFiClient &in, String &line, uint32_t timeoutMs) {
  line = "";
  uint32_t t0 = millis();
  while (millis() - t0 < timeoutMs) {
    while (in.available()) {
      char ch = (char)in.read();
      if (ch == '\n') return true;
      if (ch != '\r') line += ch;
      if (line.length() > 512) return false;
    }
    if (!in.connected()) return false;
    delay(2);
  }
  return false;
}

// ---------- 双向泵 ----------
void pump(WiFiClient &a, WiFiClient &b, uint32_t idleMs) {
  uint8_t buf[TUNNEL_BUF];  // 必须是每任务独立, 不能 static（多隧道会互相踩踏）
  uint32_t lastData = millis();
  while (a.connected() && b.connected()) {
    bool act = false;
    int n;
    while ((n = a.available()) > 0) {
      int r = a.read(buf, n < TUNNEL_BUF ? n : TUNNEL_BUF);
      if (r > 0) { b.write(buf, r); act = true; }
    }
    while ((n = b.available()) > 0) {
      int r = b.read(buf, n < TUNNEL_BUF ? n : TUNNEL_BUF);
      if (r > 0) { a.write(buf, r); act = true; }
    }
    if (act) lastData = millis();
    if (millis() - lastData > idleMs) break;
    delay(1);
  }
}

// ---------- 隧道任务 ----------
struct TunnelJob {
  String id;
  String host;
  uint16_t port;
};

void tunnelTask(void *arg) {
  TunnelJob *job = (TunnelJob *)arg;
  gActiveTunnels++;

  WiFiClient data, remote;
  data.setNoDelay(true);
  remote.setNoDelay(true);
  remote.setTimeout(8000);   // 弱信号下目标侧建连放宽(默认 3s)
  data.setTimeout(8000);

  // 先连目标，成功后再向控制端开数据隧道，避免控制端拿到 TREADY 却等不到流量
  if (!remote.connect(job->host.c_str(), job->port)) {
    logf("[tun %s] 目标 %s:%u 不可达", job->id.c_str(), job->host.c_str(), job->port);
    ctrlSend("ERR " + job->id + " target-connect\n");
    goto DONE;
  }
  if (!data.connect(CTRL_HOST, CTRL_PORT)) {
    logf("[tun %s] 数据通道连接失败", job->id.c_str());
    ctrlSend("ERR " + job->id + " data-connect\n");
    remote.stop();
    goto DONE;
  }
  // TREADY 必须走数据通道（控制通道只走 OK/ERR/HB）
  data.print("TREADY " + job->id + "\n");
  data.flush();

  logf("[tun %s] %s:%u 已连通, 透传中 (活动=%d)", job->id.c_str(),
       job->host.c_str(), job->port, gActiveTunnels);
  ctrlSend("OK " + job->id + "\n");
  pump(data, remote, TUNNEL_IDLE_MS);
  data.stop();
  remote.stop();
  logf("[tun %s] 结束, 堆=%u", job->id.c_str(), (unsigned)ESP.getFreeHeap());

DONE:
  delete job;
  gActiveTunnels--;
  xSemaphoreGive(gTunnelSlots);
  vTaskDelete(NULL);
}

void startTunnel(const String &id, const String &host, uint16_t port) {
  if (gTunnelSlots == nullptr) return;
  if (xSemaphoreTake(gTunnelSlots, pdMS_TO_TICKS(3000)) != pdTRUE) {
    logf("[tun %s] 并发已满(%d), 拒绝", id.c_str(), MAX_TUNNELS);
    ctrlSend("ERR " + id + " busy\n");
    return;
  }
  TunnelJob *job = new TunnelJob{id, host, port};
  BaseType_t ok = xTaskCreate(tunnelTask, "tunnel", TUNNEL_STACK, job, 2, nullptr);
  if (ok != pdPASS) {
    logf("[tun %s] 任务创建失败", id.c_str());
    delete job;
    xSemaphoreGive(gTunnelSlots);
    ctrlSend("ERR " + id + " task-create\n");
    return;
  }
  gTunnelTotal++;
}

// ---------- 状态上报 ----------
String statusLine() {
  char buf[192];
  snprintf(buf, sizeof(buf),
           "STAT uptime=%lus heap=%u rssi=%d ip=%s tunnels=%d total=%lu",
           millis() / 1000UL, (unsigned)ESP.getFreeHeap(), WiFi.RSSI(),
           WiFi.localIP().toString().c_str(), gActiveTunnels,
           (unsigned long)gTunnelTotal);
  return String(buf);
}

// ---------- 控制会话 ----------
void runControlSession() {
  gCtrl.setNoDelay(true);
  // v4: HELLO 尾部附 ssid=/gw=，适配器据此判断设备是否在期望网络上；桶名 esp32桶
  gCtrl.printf("HELLO esp32桶 %s %s ssid=%s gw=%s\n",
               WiFi.localIP().toString().c_str(), CTRL_SECRET,
               WiFi.SSID().c_str(), WiFi.gatewayIP().toString().c_str());
  gCtrl.flush();
  logf("[ctrl] 已连上 %s, 等指令", CTRL_HOST.toString().c_str());

  uint32_t lastHb = millis();
  uint32_t lastRx = millis();
  uint32_t lastScan = millis();
  bool scanning = false;

  while (gCtrl.connected() && WiFi.status() == WL_CONNECTED) {
    String line;
    bool got = readLine(gCtrl, line, 1000);
    uint32_t now = millis();

    if (got) {
      lastRx = now;
      if (line.startsWith("T ")) {
        // "T <id> <host>:<port>"
        int s1 = line.indexOf(' ');
        int s2 = line.indexOf(' ', s1 + 1);
        if (s1 < 0 || s2 < 0) {
          ctrlSend("ERR bad-target\n");
        } else {
          String id = line.substring(s1 + 1, s2);
          String hp = line.substring(s2 + 1);
          int colon = hp.lastIndexOf(':');
          if (colon > 0) {
            uint32_t p = hp.substring(colon + 1).toInt();
            if (p > 0 && p < 65536)
              startTunnel(id, hp.substring(0, colon), (uint16_t)p);
            else
              ctrlSend("ERR " + id + " bad-port\n");
          } else {
            ctrlSend("ERR " + id + " bad-target\n");
          }
        }
      } else if (line == "PING") {
        ctrlSend("PONG\n");
      } else if (line == "STAT") {
        ctrlSend(statusLine() + "\n");
      } else if (line.startsWith("PONG")) {
        // 心跳应答, 无需处理
      } else if (line == "BYE") {
        logf("[ctrl] 控制端要求断开");
        break;
      }
    }

    // 已联网时每 2 分钟异步扫描一次: PREFERRED_SSID 进入范围则切过去
    if (!scanning && curSsid != PREFERRED_SSID && now - lastScan > PREFERRED_SCAN_MS) {
      lastScan = now;
      WiFi.scanNetworks(true);   // 异步扫描, 不阻塞控制通道
      scanning = true;
    }
    if (scanning) {
      int n = WiFi.scanComplete();
      if (n >= 0) {               // 扫描完成 (n<0 表示仍在扫)
        bool found = false;
        for (int i = 0; i < n; i++)
          if (WiFi.SSID(i) == PREFERRED_SSID) { found = true; break; }
        WiFi.scanDelete();
        scanning = false;
        if (found) {
          logf("[WiFi] %s 已在范围内, 切换网络后重连控制端", PREFERRED_SSID);
          gWantPreferred = true;
          break;
        }
      }
    }

    // 心跳: 20s 无我方发包则发 HB
    if (now - lastHb > HEARTBEAT_MS) {
      lastHb = now;
      ctrlSend("HB\n");
    }
    // 90s 完全收不到控制端任何字节 => 链路已死
    if (now - lastRx > 90000UL) {
      logf("[ctrl] 90s 无回包, 主动断开重连");
      break;
    }
  }
  gCtrl.stop();
  logf("[ctrl] 断开, 堆=%u", (unsigned)ESP.getFreeHeap());
}

void setup() {
  Serial.begin(115200);
  delay(300);
  // 凭据只存 RAM: persistent 必须在任何 WiFi.mode() 之前设(低层 init 只跑一次),
  // 之后 begin() 既不写 NVS, 也不会从 NVS 读回任何其他网络。
  WiFi.persistent(false);
  {
    // 抹除旧固件存到 NVS 的其他 WiFi 连接(nvs.net 命名空间), 板上只保留 PREFERRED_SSID。
    // RAM 存储下该命名空间之后不再被写入, 每次开机清一次保证无残留。
    Preferences nvsNet;
    nvsNet.begin("nvs.net", false);
    nvsNet.clear();
    nvsNet.end();
  }
  logf("[boot] 其他 WiFi 凭据已清除, 仅保留 PREFERRED_SSID");
  // 关键修复: ESP32 默认 region 01 只含 CH1-11; CN 区放开到 CH13(某些 FAST 光猫在 CH13)
  wifi_country_t cty{};
  strncpy(cty.cc, "CN", 2);
  cty.schan = 1; cty.nchan = 13; cty.policy = WIFI_COUNTRY_POLICY_MANUAL;
  esp_wifi_set_country(&cty);
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, HIGH);
  esp_log_level_set("wifi", ESP_LOG_VERBOSE);    // 排障: 打印 supplicant 协商细节
  esp_log_level_set("wpa",  ESP_LOG_VERBOSE);
  {
    WiFi.mode(WIFI_STA);   // 先起 WiFi(创建 default event loop), 否则事件注册静默失败
    esp_event_handler_instance_t inst = nullptr;
    esp_err_t re1 = esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID, onWiFiEvent, nullptr, &inst);
    esp_err_t re2 = esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP, onWiFiEvent, nullptr, &inst);
    logf("[evt] register wifi=%d ip=%d (0=OK)", re1, re2);
  }
  logf("\n=== esp32 proxy bucket v5 (esp32桶) ===");
  logf("[boot] 堆=%u 芯片=%s rev=%d", (unsigned)ESP.getFreeHeap(),
       ESP.getChipModel(), ESP.getChipRevision());
  logf("[boot] MAC=%s", WiFi.macAddress().c_str());

  gTunnelSlots = xSemaphoreCreateCounting(MAX_TUNNELS, MAX_TUNNELS);
  gCtrlWriteMtx = xSemaphoreCreateMutex();
  connectWiFi();
  if (WiFi.status() == WL_CONNECTED) netProbe();   // 一次性诊断: LAN/外网/目标端口
}

void loop() {
  static uint32_t lastBlink = 0;
  static bool ledOn = false;
  static uint32_t lastFall = 0;

  // WiFi 掉线重连（首选失败时自动 fallback 到备选）
  if (WiFi.status() != WL_CONNECTED) {
    // 快闪 = 无 WiFi
    if (millis() - lastBlink > 120) { lastBlink = millis(); ledOn = !ledOn; digitalWrite(LED_PIN, ledOn); }
    if (millis() - lastFall > 8000) {
      lastFall = millis();
      checkWifiFallback();
    }
    delay(50);
    return;
  }

  // 连控制端（阻塞至会话结束）
  digitalWrite(LED_PIN, LOW);  // 有 WiFi 常亮
  if (gWantPreferred) {
      gWantPreferred = false;
      logf("[WiFi] 切换到 %s ...", PREFERRED_SSID);
      if (connectPreferred()) {
        logf("[WiFi] 已切换到 %s IP=%s", PREFERRED_SSID, WiFi.localIP().toString().c_str());
      } else {
        logf("[WiFi] 切换 %s 失败, 走断线重连流程", PREFERRED_SSID);
        return;
      }
  }
  delay(1000);                         // 新网络刚连上, 给 lwIP/ARP 稳定时间再建 TCP
  logf("[ctrl] 连接 %s:%u ...", CTRL_HOST.toString().c_str(), CTRL_PORT);
  gCtrl.setTimeout(8000);              // 弱信号下 SYN 重传疗程长, 放宽建连等待(默认 3s)
  if (!gCtrl.connect(CTRL_HOST, CTRL_PORT)) {
    logf("[ctrl] 连接失败, 3s 后重试");
    delay(3000);
    return;
  }
  runControlSession();
  delay(2000);  // 重连退避
}
