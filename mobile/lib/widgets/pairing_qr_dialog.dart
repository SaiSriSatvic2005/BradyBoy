import 'dart:convert';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:qr_flutter/qr_flutter.dart';
import '../services/brady_api_client.dart';
import '../theme/brady_theme.dart';

/// Shows a real scannable QR pairing dialog with URL switcher chips and copyable JSON.
Future<String?> showPairingQrDialog(
  BuildContext context,
  BradyApiClient client,
) async {
  try {
    final payload = await client.getQrPairingPayload();
    if (!context.mounted) return null;

    final rawUrls = (payload['urls'] as List<dynamic>?) ?? const [];
    final urls = <String>[
      for (final u in rawUrls)
        if (u.toString().trim().isNotEmpty) u.toString().trim(),
    ];
    final initialUrl = (payload['base_url'] ?? '').toString().trim();
    if (initialUrl.isNotEmpty && !urls.contains(initialUrl)) {
      urls.insert(0, initialUrl);
    }
    String selectedUrl = initialUrl.isNotEmpty
        ? initialUrl
        : (urls.isNotEmpty ? urls.first : client.baseUrl);
    bool showJson = false;
    bool copied = false;

    Map<String, dynamic> buildEffectivePayload(String url) => {
          ...payload,
          'base_url': url,
        };

    await showDialog<void>(
      context: context,
      builder: (ctx) => StatefulBuilder(
        builder: (ctx, setDialogState) {
          final effective = buildEffectivePayload(selectedUrl);
          final compactJson = jsonEncode(effective);
          final prettyJson = const JsonEncoder.withIndent('  ').convert(effective);
          final label = (payload['label'] ?? '').toString().trim();

          return AlertDialog(
            title: const Text('Pair Phone with Brady'),
            content: SingleChildScrollView(
              child: ConstrainedBox(
                constraints: const BoxConstraints(maxWidth: 360),
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(
                      label.isNotEmpty
                          ? 'Scan this QR from Brady Mobile → Settings → Scan QR ($label).'
                          : 'Scan this QR from Brady Mobile → Settings → Scan QR.',
                      textAlign: TextAlign.center,
                      style: Theme.of(ctx).textTheme.bodySmall,
                    ),
                    const SizedBox(height: 14),
                    Container(
                      padding: const EdgeInsets.all(14),
                      decoration: BoxDecoration(
                        color: Colors.white,
                        borderRadius: BorderRadius.circular(18),
                        boxShadow: [
                          BoxShadow(
                            color: Colors.black.withValues(alpha: 0.18),
                            blurRadius: 16,
                            offset: const Offset(0, 6),
                          ),
                        ],
                      ),
                      child: QrImageView(
                        data: compactJson,
                        version: QrVersions.auto,
                        size: 220,
                        backgroundColor: Colors.white,
                        errorCorrectionLevel: QrErrorCorrectLevel.M,
                        gapless: true,
                      ),
                    ),
                    const SizedBox(height: 12),
                    SelectableText(
                      selectedUrl,
                      style: BradyTheme.mono(size: 12),
                      textAlign: TextAlign.center,
                    ),
                    if (urls.length > 1) ...[
                      const SizedBox(height: 10),
                      Wrap(
                        spacing: 6,
                        runSpacing: 6,
                        alignment: WrapAlignment.center,
                        children: [
                          for (final u in urls)
                            ChoiceChip(
                              label: Text(
                                u.replaceFirst(RegExp(r'^https?://'), ''),
                                style: const TextStyle(fontSize: 11),
                              ),
                              selected: u == selectedUrl,
                              onSelected: (_) => setDialogState(() {
                                selectedUrl = u;
                                copied = false;
                              }),
                            ),
                        ],
                      ),
                    ],
                    const SizedBox(height: 8),
                    TextButton.icon(
                      onPressed: () => setDialogState(() => showJson = !showJson),
                      icon: Icon(
                        showJson ? Icons.visibility_off_outlined : Icons.code_rounded,
                        size: 16,
                      ),
                      label: Text(showJson ? 'Hide Pairing JSON' : 'Show Pairing JSON'),
                    ),
                    if (showJson)
                      Container(
                        width: double.maxFinite,
                        padding: const EdgeInsets.all(10),
                        decoration: BoxDecoration(
                          color: Colors.black.withValues(alpha: 0.12),
                          borderRadius: BorderRadius.circular(10),
                        ),
                        child: SelectableText(prettyJson, style: BradyTheme.mono(size: 10.5)),
                      ),
                  ],
                ),
              ),
            ),
            actions: [
              TextButton.icon(
                onPressed: () {
                  Clipboard.setData(ClipboardData(text: compactJson));
                  setDialogState(() => copied = true);
                },
                icon: Icon(copied ? Icons.check_rounded : Icons.copy_rounded, size: 16),
                label: Text(copied ? 'Copied' : 'Copy JSON'),
              ),
              FilledButton(
                onPressed: () => Navigator.pop(ctx),
                child: const Text('Done'),
              ),
            ],
          );
        },
      ),
    );
    return null;
  } catch (e) {
    return e.toString().replaceFirst('Exception: ', '');
  }
}
