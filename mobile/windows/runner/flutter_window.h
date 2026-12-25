#ifndef RUNNER_FLUTTER_WINDOW_H_
#define RUNNER_FLUTTER_WINDOW_H_

#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>
#include <flutter/method_channel.h>
#include <flutter/standard_method_codec.h>

#include <memory>

#include "win32_window.h"

// Hosts the Flutter view inside a frameless, sculpted royal-glass Win32 shell
// with live behind-window backdrop sampling for adaptive background colors.
class FlutterWindow : public Win32Window {
 public:
  explicit FlutterWindow(const flutter::DartProject& project);
  virtual ~FlutterWindow();

 protected:
  bool OnCreate() override;
  void OnDestroy() override;
  LRESULT MessageHandler(HWND window, UINT const message, WPARAM const wparam,
                         LPARAM const lparam) noexcept override;

 private:
  void SetupWindowChannel();
  void UpdateSculptedRegion(HWND hwnd);
  flutter::EncodableMap SampleBackdropBehindWindow(HWND hwnd);

  flutter::DartProject project_;
  std::unique_ptr<flutter::FlutterViewController> flutter_controller_;
  std::unique_ptr<flutter::MethodChannel<flutter::EncodableValue>>
      window_channel_;
  bool sculpted_enabled_ = true;
  double left_shoulder_ = 258.0;
  double right_shoulder_ = 304.0;
  double notch_depth_ = 26.0;
  double corner_radius_ = 26.0;
};

#endif  // RUNNER_FLUTTER_WINDOW_H_
