#include <flutter/dart_project.h>
#include <flutter/flutter_view_controller.h>
#include <windows.h>

#include "flutter_window.h"
#include "utils.h"

int APIENTRY wWinMain(_In_ HINSTANCE instance, _In_opt_ HINSTANCE prev,
                      _In_ wchar_t *command_line, _In_ int show_command) {
  // Attach to console when present (e.g., 'flutter run') or create a
  // new console when running with a debugger.
  if (!::AttachConsole(ATTACH_PARENT_PROCESS) && ::IsDebuggerPresent()) {
    CreateAndAttachConsole();
  }

  // Initialize COM, so that it is available for use in the library and/or
  // plugins.
  ::CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);

  flutter::DartProject project(L"data");

  std::vector<std::string> command_line_arguments =
      GetCommandLineArguments();

  project.set_dart_entrypoint_arguments(std::move(command_line_arguments));

  FlutterWindow window(project);
  int scr_w = ::GetSystemMetrics(SM_CXSCREEN);
  int scr_h = ::GetSystemMetrics(SM_CYSCREEN);
  UINT win_w = 1240;
  UINT win_h = 790;
  UINT origin_x = scr_w > static_cast<int>(win_w) ? static_cast<UINT>((scr_w - win_w) / 2) : 40;
  UINT origin_y = scr_h > static_cast<int>(win_h) ? static_cast<UINT>((scr_h - win_h) / 2) : 24;
  Win32Window::Point origin(origin_x, origin_y);
  Win32Window::Size size(win_w, win_h);
  if (!window.Create(L"Brady AI Assistant", origin, size)) {
    return EXIT_FAILURE;
  }
  window.SetQuitOnClose(true);

  ::MSG msg;
  while (::GetMessage(&msg, nullptr, 0, 0)) {
    ::TranslateMessage(&msg);
    ::DispatchMessage(&msg);
  }

  ::CoUninitialize();
  return EXIT_SUCCESS;
}
