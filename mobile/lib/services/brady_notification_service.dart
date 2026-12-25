import 'dart:io';
import 'package:flutter/services.dart';

class BradyNotificationService {
  static const MethodChannel _channel =
      MethodChannel('com.example.brady_mobile/notifications');

  static Future<void> requestPermission() async {
    if (!Platform.isAndroid) return;
    try {
      await _channel.invokeMethod('requestPermission');
    } catch (_) {}
  }

  static Future<bool> showReminderNotification({
    required int id,
    required String title,
    required String body,
    int unreadCount = 1,
  }) async {
    if (!Platform.isAndroid) return false;
    try {
      final res = await _channel.invokeMethod<bool>(
        'showReminderNotification',
        {
          'id': id,
          'title': title,
          'body': body,
          'unreadCount': unreadCount,
        },
      );
      return res ?? false;
    } catch (_) {
      return false;
    }
  }
}
