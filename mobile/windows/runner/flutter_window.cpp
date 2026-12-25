#include "flutter_window.h"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <optional>
#include <string>
#include <vector>

#include <dwmapi.h>
#include <flutter_windows.h>

#include "flutter/generated_plugin_registrant.h"

#ifndef WDA_NONE
#define WDA_NONE 0x00000000
#endif

#ifndef DWMWA_WINDOW_CORNER_PREFERENCE
#define DWMWA_WINDOW_CORNER_PREFERENCE 33
#endif

#ifndef DWMWCP_DONOTROUND
#define DWMWCP_DONOTROUND 1
#endif

#ifndef DWMWA_BORDER_COLOR
#define DWMWA_BORDER_COLOR 34
#endif

#ifndef DWMWA_COLOR_NONE
#define DWMWA_COLOR_NONE 0xFFFFFFFE
#endif

namespace {

constexpr double kPi = 3.14159265358979323846;

struct PtF {
  double x;
  double y;
};

void AppendCubicBezier(std::vector<POINT>& out, PtF p0, PtF p1, PtF p2, PtF p3,
                       int steps = 16) {
  for (int i = 1; i <= steps; ++i) {
    double t = static_cast<double>(i) / static_cast<double>(steps);
    double u = 1.0 - t;
    double x = (u * u * u) * p0.x + 3.0 * (u * u) * t * p1.x +
               3.0 * u * (t * t) * p2.x + (t * t * t) * p3.x;
    double y = (u * u * u) * p0.y + 3.0 * (u * u) * t * p1.y +
               3.0 * u * (t * t) * p2.y + (t * t * t) * p3.y;
    out.push_back(POINT{static_cast<LONG>(std::lround(x)),
                        static_cast<LONG>(std::lround(y))});
  }
}

void AppendArc(std::vector<POINT>& out, double cx, double cy, double r,
               double start_deg, double end_deg, int steps = 10) {
  for (int i = 0; i <= steps; ++i) {
    double t = static_cast<double>(i) / static_cast<double>(steps);
    double rad = (start_deg + (end_deg - start_deg) * t) * kPi / 180.0;
    out.push_back(POINT{static_cast<LONG>(std::lround(cx + std::cos(rad) * r)),
                        static_cast<LONG>(std::lround(cy + std::sin(rad) * r))});
  }
}

std::string WideToUtf8(const std::wstring& wide) {
  if (wide.empty()) return "";
  int needed = WideCharToMultiByte(CP_UTF8, 0, wide.c_str(),
                                   static_cast<int>(wide.size()), nullptr, 0,
                                   nullptr, nullptr);
  if (needed <= 0) return "";
  std::string out(needed, '\0');
  WideCharToMultiByte(CP_UTF8, 0, wide.c_str(), static_cast<int>(wide.size()),
                      out.data(), needed, nullptr, nullptr);
  return out;
}

std::string GetWallpaperPathUtf8() {
  wchar_t buf[MAX_PATH] = {0};
  if (SystemParametersInfoW(SPI_GETDESKWALLPAPER, MAX_PATH, buf, 0)) {
    return WideToUtf8(std::wstring(buf));
  }
  return "";
}

}  // namespace

FlutterWindow::FlutterWindow(const flutter::DartProject& project)
    : project_(project) {}

FlutterWindow::~FlutterWindow() {}

bool FlutterWindow::OnCreate() {
  if (!Win32Window::OnCreate()) {
    return false;
  }

  HWND hwnd = GetHandle();
  // Disable Win11's 8px DWM corner rounding & default outer border so our custom
  // 26px sculpted HRGN controls the exact silhouette with zero dark corner wedges.
  DWORD corner_pref = DWMWCP_DONOTROUND;
  DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, &corner_pref,
                        sizeof(corner_pref));
  COLORREF border_none = DWMWA_COLOR_NONE;
  DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, &border_none,
                        sizeof(border_none));

  // Keep the window capturable (WDA_NONE) so user screenshots, Snipping Tool,
  // and screen-sharing always work normally. Backdrop sampling reads a thin
  // perimeter ring outside the window bounds instead of excluding this window.
  SetWindowDisplayAffinity(hwnd, WDA_NONE);

  RECT frame = GetClientArea();
  flutter_controller_ = std::make_unique<flutter::FlutterViewController>(
      frame.right - frame.left, frame.bottom - frame.top, project_);
  if (!flutter_controller_->engine() || !flutter_controller_->view()) {
    return false;
  }
  RegisterPlugins(flutter_controller_->engine());
  SetChildContent(flutter_controller_->view()->GetNativeWindow());
  SetupWindowChannel();
  UpdateSculptedRegion(hwnd);

  flutter_controller_->engine()->SetNextFrameCallback([&]() {
    this->Show();
  });
  flutter_controller_->ForceRedraw();

  return true;
}

void FlutterWindow::SetupWindowChannel() {
  window_channel_ =
      std::make_unique<flutter::MethodChannel<flutter::EncodableValue>>(
          flutter_controller_->engine()->messenger(),
          "com.brady.desktop/window",
          &flutter::StandardMethodCodec::GetInstance());

  window_channel_->SetMethodCallHandler(
      [this](const flutter::MethodCall<flutter::EncodableValue>& call,
             std::unique_ptr<flutter::MethodResult<flutter::EncodableValue>>
                 result) {
        HWND hwnd = GetHandle();
        const std::string& method = call.method_name();
        if (method == "startDrag") {
          ReleaseCapture();
          SendMessage(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0);
          result->Success(flutter::EncodableValue(true));
          return;
        }
        if (method == "minimize") {
          ShowWindow(hwnd, SW_MINIMIZE);
          result->Success(flutter::EncodableValue(true));
          return;
        }
        if (method == "toggleMaximize") {
          if (IsZoomed(hwnd)) {
            ShowWindow(hwnd, SW_RESTORE);
          } else {
            ShowWindow(hwnd, SW_MAXIMIZE);
          }
          UpdateSculptedRegion(hwnd);
          result->Success(flutter::EncodableValue(IsZoomed(hwnd) != FALSE));
          return;
        }
        if (method == "isMaximized") {
          result->Success(flutter::EncodableValue(IsZoomed(hwnd) != FALSE));
          return;
        }
        if (method == "close") {
          PostMessage(hwnd, WM_CLOSE, 0, 0);
          result->Success(flutter::EncodableValue(true));
          return;
        }
        if (method == "setSculptedShape") {
          if (const auto* args =
                  std::get_if<flutter::EncodableMap>(call.arguments())) {
            auto read_double = [&](const char* key, double fallback) -> double {
              auto it = args->find(flutter::EncodableValue(key));
              if (it == args->end()) return fallback;
              if (const auto* d = std::get_if<double>(&it->second)) return *d;
              if (const auto* i = std::get_if<int>(&it->second))
                return static_cast<double>(*i);
              return fallback;
            };
            auto en_it = args->find(flutter::EncodableValue("enabled"));
            if (en_it != args->end()) {
              if (const auto* b = std::get_if<bool>(&en_it->second)) {
                sculpted_enabled_ = *b;
              }
            }
            left_shoulder_ = read_double("leftShoulderW", left_shoulder_);
            right_shoulder_ = read_double("rightShoulderW", right_shoulder_);
            notch_depth_ = read_double("notchDepth", notch_depth_);
            corner_radius_ = read_double("cornerRadius", corner_radius_);
          }
          UpdateSculptedRegion(hwnd);
          result->Success(flutter::EncodableValue(true));
          return;
        }
        if (method == "sampleBackdrop") {
          result->Success(flutter::EncodableValue(SampleBackdropBehindWindow(hwnd)));
          return;
        }
        result->NotImplemented();
      });
}

void FlutterWindow::UpdateSculptedRegion(HWND hwnd) {
  if (!hwnd || !IsWindow(hwnd)) return;
  if (IsZoomed(hwnd) || !sculpted_enabled_) {
    SetWindowRgn(hwnd, nullptr, TRUE);
    return;
  }

  RECT wr{};
  RECT cr{};
  if (!GetWindowRect(hwnd, &wr) || !GetClientRect(hwnd, &cr)) return;
  const double w = static_cast<double>(cr.right - cr.left);
  const double h = static_cast<double>(cr.bottom - cr.top);
  if (w < 120.0 || h < 120.0) return;

  // Align HRGN (window coordinates) precisely to client area (Flutter canvas).
  POINT client_origin{0, 0};
  ClientToScreen(hwnd, &client_origin);
  const double ox = static_cast<double>(client_origin.x - wr.left);
  const double oy = static_cast<double>(client_origin.y - wr.top);

  HMONITOR monitor = MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST);
  UINT dpi = monitor ? FlutterDesktopGetDpiForMonitor(monitor) : 96;
  const double scale = dpi > 0 ? (dpi / 96.0) : 1.0;

  const double r = std::min({corner_radius_ * scale, w * 0.12, h * 0.12});
  const bool use_notch = w >= 680.0 * scale && notch_depth_ > 1.0;
  const double notch_d = use_notch ? (notch_depth_ * scale) : 0.0;
  const double trans = use_notch ? (44.0 * scale) : 0.0;

  std::vector<POINT> pts;
  pts.reserve(240);

  if (use_notch) {
    double ls = std::min(left_shoulder_ * scale, w * 0.34);
    double rs = w - std::min(right_shoulder_ * scale, w * 0.36);
    if (rs - ls < trans * 2.4) {
      ls = w * 0.30;
      rs = w * 0.70;
    }

    // Top-left outer corner -> left brand shoulder -> sculpted dip -> right controls shoulder
    AppendArc(pts, ox + r, oy + r, r, 180.0, 270.0, 28);
    pts.push_back(POINT{static_cast<LONG>(std::lround(ox + ls)),
                        static_cast<LONG>(std::lround(oy))});
    AppendCubicBezier(pts, PtF{ox + ls, oy}, PtF{ox + ls + trans * 0.56, oy},
                      PtF{ox + ls + trans * 0.44, oy + notch_d},
                      PtF{ox + ls + trans, oy + notch_d}, 24);
    pts.push_back(POINT{static_cast<LONG>(std::lround(ox + rs - trans)),
                        static_cast<LONG>(std::lround(oy + notch_d))});
    AppendCubicBezier(pts, PtF{ox + rs - trans, oy + notch_d},
                      PtF{ox + rs - trans * 0.44, oy + notch_d},
                      PtF{ox + rs - trans * 0.56, oy}, PtF{ox + rs, oy}, 24);
    AppendArc(pts, ox + w - r, oy + r, r, 270.0, 360.0, 28);
  } else {
    AppendArc(pts, ox + r, oy + r, r, 180.0, 270.0, 28);
    AppendArc(pts, ox + w - r, oy + r, r, 270.0, 360.0, 28);
  }
  AppendArc(pts, ox + w - r, oy + h - r, r, 0.0, 90.0, 28);
  AppendArc(pts, ox + r, oy + h - r, r, 90.0, 180.0, 28);

  HRGN rgn = CreatePolygonRgn(pts.data(), static_cast<int>(pts.size()), WINDING);
  if (rgn) {
    // OS takes ownership of rgn upon success.
    SetWindowRgn(hwnd, rgn, TRUE);
  }
}

flutter::EncodableMap FlutterWindow::SampleBackdropBehindWindow(HWND hwnd) {
  flutter::EncodableMap out;
  out[flutter::EncodableValue("wallpaperPath")] =
      flutter::EncodableValue(GetWallpaperPathUtf8());
  out[flutter::EncodableValue("source")] = flutter::EncodableValue("wallpaper");
  out[flutter::EncodableValue("captureExcluded")] =
      flutter::EncodableValue(false);

  if (!hwnd || !IsWindow(hwnd)) {
    return out;
  }

  RECT wr{};
  if (!GetWindowRect(hwnd, &wr)) return out;
  const int win_w = wr.right - wr.left;
  const int win_h = wr.bottom - wr.top;
  if (win_w < 80 || win_h < 80) return out;

  // Sample a thin perimeter ring OUTSIDE Brady's own window so adaptive
  // Obsidian/Pearl glass matches surrounding apps without blocking screenshots.
  HDC screen_dc = GetDC(nullptr);
  if (!screen_dc) return out;

  const int v_left = GetSystemMetrics(SM_XVIRTUALSCREEN);
  const int v_top = GetSystemMetrics(SM_YVIRTUALSCREEN);
  const int v_right = v_left + GetSystemMetrics(SM_CXVIRTUALSCREEN);
  const int v_bottom = v_top + GetSystemMetrics(SM_CYVIRTUALSCREEN);
  const int pad = 18;

  double sum_r = 0.0, sum_g = 0.0, sum_b = 0.0, sum_lum = 0.0;
  double sat_r = 0.0, sat_g = 0.0, sat_b = 0.0, sat_w = 0.0;
  int hits = 0;

  auto accumulate_px = [&](int px, int py) {
    if (px < v_left || px >= v_right || py < v_top || py >= v_bottom) return;
    COLORREF col = GetPixel(screen_dc, px, py);
    if (col == CLR_INVALID) return;
    const double r = static_cast<double>(GetRValue(col));
    const double g = static_cast<double>(GetGValue(col));
    const double b = static_cast<double>(GetBValue(col));
    sum_r += r;
    sum_g += g;
    sum_b += b;
    sum_lum += (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0;
    const double mx = std::max({r, g, b});
    const double mn = std::min({r, g, b});
    const double sat = mx > 1.0 ? (mx - mn) / mx : 0.0;
    const double wt = 0.08 + sat * sat;
    sat_r += r * wt;
    sat_g += g * wt;
    sat_b += b * wt;
    sat_w += wt;
    ++hits;
  };

  constexpr int kSteps = 7;
  for (int i = 0; i < kSteps; ++i) {
    const double frac = (i + 0.5) / static_cast<double>(kSteps);
    const int sx = wr.left + static_cast<int>(win_w * frac);
    const int sy = wr.top + static_cast<int>(win_h * frac);
    accumulate_px(sx, wr.top - pad);
    accumulate_px(sx, wr.bottom + pad);
    accumulate_px(wr.left - pad, sy);
    accumulate_px(wr.right + pad, sy);
  }
  ReleaseDC(nullptr, screen_dc);

  if (hits > 0) {
    const double mean_lum = sum_lum / hits;
    const int dom_r = static_cast<int>(std::lround(sat_w > 0 ? sat_r / sat_w : sum_r / hits));
    const int dom_g = static_cast<int>(std::lround(sat_w > 0 ? sat_g / sat_w : sum_g / hits));
    const int dom_b = static_cast<int>(std::lround(sat_w > 0 ? sat_b / sat_w : sum_b / hits));
    out[flutter::EncodableValue("luminance")] = flutter::EncodableValue(mean_lum);
    out[flutter::EncodableValue("r")] = flutter::EncodableValue(std::clamp(dom_r, 0, 255));
    out[flutter::EncodableValue("g")] = flutter::EncodableValue(std::clamp(dom_g, 0, 255));
    out[flutter::EncodableValue("b")] = flutter::EncodableValue(std::clamp(dom_b, 0, 255));
  }
  return out;
}

void FlutterWindow::OnDestroy() {
  window_channel_ = nullptr;
  if (flutter_controller_) {
    flutter_controller_ = nullptr;
  }
  Win32Window::OnDestroy();
}

LRESULT
FlutterWindow::MessageHandler(HWND hwnd, UINT const message,
                              WPARAM const wparam,
                              LPARAM const lparam) noexcept {
  if (flutter_controller_) {
    std::optional<LRESULT> result =
        flutter_controller_->HandleTopLevelWindowProc(hwnd, message, wparam,
                                                      lparam);
    if (result) {
      return *result;
    }
  }

  switch (message) {
    case WM_FONTCHANGE:
      if (flutter_controller_) {
        flutter_controller_->engine()->ReloadSystemFonts();
      }
      break;
    case WM_SIZE:
      Win32Window::MessageHandler(hwnd, message, wparam, lparam);
      UpdateSculptedRegion(hwnd);
      if (window_channel_) {
        window_channel_->InvokeMethod(
            "onWindowMovedOrResized",
            std::make_unique<flutter::EncodableValue>(IsZoomed(hwnd) != FALSE));
      }
      return 0;
    case WM_MOVE:
      if (window_channel_) {
        window_channel_->InvokeMethod("onWindowMovedOrResized", nullptr);
      }
      break;
    case WM_EXITSIZEMOVE:
      if (window_channel_) {
        window_channel_->InvokeMethod("onWindowMovedOrResized", nullptr);
      }
      break;
  }

  return Win32Window::MessageHandler(hwnd, message, wparam, lparam);
}
