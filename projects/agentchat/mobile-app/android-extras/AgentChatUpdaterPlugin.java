package com.cc.agentchat.mobile;

import android.content.ClipData;
import android.content.Intent;
import android.content.pm.ApplicationInfo;
import android.content.pm.Signature;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
import android.webkit.MimeTypeMap;
import androidx.core.content.FileProvider;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import java.io.BufferedInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.security.MessageDigest;
import java.net.InetAddress;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.Locale;

@CapacitorPlugin(name = "AgentChatUpdater")
public class AgentChatUpdaterPlugin extends Plugin {

    private static final AtomicBoolean DOWNLOADING = new AtomicBoolean(false);
    private static final AtomicBoolean OPENING_FILE = new AtomicBoolean(false);
    private static final long MAX_APK_BYTES = 80L * 1024L * 1024L;
    private static final long MAX_DOC_BYTES = 100L * 1024L * 1024L;

    @PluginMethod
    public void getAppVersion(PluginCall call) {
        try {
            PackageManager pm = getContext().getPackageManager();
            PackageInfo pi = pm.getPackageInfo(getContext().getPackageName(), 0);
            long code = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P
                ? pi.getLongVersionCode()
                : (long) pi.versionCode;
            JSObject ret = new JSObject();
            ret.put("versionName", pi.versionName != null ? pi.versionName : "0.0.0");
            ret.put("versionCode", code);
            ret.put("preview", getContext().getPackageName().endsWith(".preview"));
            call.resolve(ret);
        } catch (Exception e) {
            call.reject("读取当前版本号失败: " + e.getMessage());
        }
    }

    @SuppressWarnings("deprecation")
    private static byte[] soleSigner(PackageInfo info) {
        Signature[] current = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P
            ? (info.signingInfo == null ? null : info.signingInfo.getApkContentsSigners())
            : info.signatures;
        if (current == null || current.length != 1 || current[0] == null) {
            throw new SecurityException("无法确认唯一的应用签名");
        }
        return current[0].toByteArray();
    }

    @SuppressWarnings("deprecation")
    private void checkArchive(File file, String version, int code) throws Exception {
        PackageManager pm = getContext().getPackageManager();
        int flags = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P ?
            PackageManager.GET_SIGNING_CERTIFICATES : PackageManager.GET_SIGNATURES;
        PackageInfo old = pm.getPackageInfo(getContext().getPackageName(), flags);
        PackageInfo next = pm.getPackageArchiveInfo(file.getAbsolutePath(), flags);
        if (next == null || next.applicationInfo == null || !old.packageName.equals(next.packageName)) {
            throw new SecurityException("安装包身份无效");
        }
        long previous = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P ? old.getLongVersionCode() : old.versionCode;
        long actual = Build.VERSION.SDK_INT >= Build.VERSION_CODES.P ? next.getLongVersionCode() : next.versionCode;
        AgentChatPairing.requireUpdate(version, code, previous, next.packageName, next.versionName, actual,
            (next.applicationInfo.flags & ApplicationInfo.FLAG_DEBUGGABLE) != 0, soleSigner(next), soleSigner(old));
    }

    @PluginMethod
    public void downloadAndInstall(PluginCall call) {
        if (getContext().getPackageName().endsWith(".preview")) {
            call.reject("测试版不接收正式版更新");
            return;
        }
        final String urlStr = call.getString("url", "").trim();
        final String expectedSha = call.getString("expectedSha256", "").trim().toLowerCase(Locale.ROOT);
        if (!expectedSha.matches("^[0-9a-f]{64}$")) {
            call.reject("缺少有效的 SHA-256 校验指纹，已拒绝安装");
            return;
        }

        final String expectedVersion = call.getString("expectedVersion", "");
        final int expectedCode = call.getInt("expectedCode", 0);
        final int expectedSize = call.getInt("expectedSize", 0);
        if (expectedCode <= 0 || expectedSize <= 0 || expectedSize > MAX_APK_BYTES) {
            call.reject("缺少已核验的版本或大小，请更新电脑端");
            return;
        }
        final String finalName = expectedSha + ".apk";
        if (!DOWNLOADING.compareAndSet(false, true)) {
            call.reject("更新任务已在进行中");
            return;
        }

        new Thread(() -> {
            HttpURLConnection conn = null;
            File tmpFile = null;
            try {
                AgentChatPairing device = AgentChatVaultPlugin.read(getContext());
                URL url = device.apkUrl(urlStr);
                AgentChatPairing.requirePrivate(InetAddress.getAllByName(url.getHost()));
                File dir = new File(getContext().getCacheDir(), "updates");
                if (!dir.exists() && !dir.mkdirs()) {
                    call.reject("无法创建应用内更新缓存目录");
                    return;
                }
                File targetFile = new File(dir, finalName);

                // 如果同版本已下载且 SHA-256 校验通过（例如刚授权完安装未知应用返回），免重复下载直接安装
                boolean alreadyValid = targetFile.isFile() && targetFile.length() == expectedSize && sha256OfFile(targetFile).equals(expectedSha);
                if (!alreadyValid) {
                    tmpFile = new File(dir, finalName + ".tmp");
                    if (tmpFile.exists()) tmpFile.delete();

                    conn = (HttpURLConnection) url.openConnection();
                    device.prepareDownload(conn);

                    int status = conn.getResponseCode();
                    if (status != 200) {
                        call.reject("下载更新包失败（HTTP " + status + "）");
                        return;
                    }

                    long total = conn.getContentLength();
                    if (total >= 0 && total != expectedSize) {
                        call.reject("更新包长度与签名清单不一致");
                        return;
                    }

                    MessageDigest md = MessageDigest.getInstance("SHA-256");
                    long downloaded = 0;
                    long lastEmit = 0;

                    try (InputStream in = new BufferedInputStream(conn.getInputStream());
                         FileOutputStream out = new FileOutputStream(tmpFile)) {
                        byte[] buf = new byte[32768];
                        int n;
                        while ((n = in.read(buf)) != -1) {
                            downloaded += n;
                            if (downloaded > expectedSize) {
                                call.reject("更新包体积超出安全上限");
                                return;
                            }
                            md.update(buf, 0, n);
                            out.write(buf, 0, n);

                            long now = System.currentTimeMillis();
                            if (now - lastEmit >= 160 || (total > 0 && downloaded == total)) {
                                lastEmit = now;
                                emitProgress(downloaded, total);
                            }
                        }
                        out.flush();
                    }

                    String actualSha = bytesToHex(md.digest());
                    if (downloaded != expectedSize || !actualSha.equals(expectedSha)) {
                        tmpFile.delete();
                        call.reject("安装包 SHA-256 校验不一致，已拦截安装");
                        return;
                    }

                    if (targetFile.exists()) targetFile.delete();
                    if (!tmpFile.renameTo(targetFile)) {
                        call.reject("更新包落盘失败");
                        return;
                    }
                    tmpFile = null;

                    // 清理旧缓存包
                    File[] cached = dir.listFiles();
                    if (cached != null) {
                        for (File f : cached) {
                            if (f.isFile() && !f.getName().equals(targetFile.getName())) {
                                f.delete();
                            }
                        }
                    }
                } else {
                    emitProgress(targetFile.length(), targetFile.length());
                }

                // Always inspect the archive, including cached installs after the user
                // returns from the Android permission screen.
                try {
                    checkArchive(targetFile, expectedVersion, expectedCode);
                } catch (Exception invalid) {
                    targetFile.delete();
                    call.reject("安装包身份校验未通过，请检查包名、正式版签名和版本号。已停止安装。");
                    return;
                }
                AgentChatPairing current = AgentChatVaultPlugin.read(getContext());
                if (!current.origin.equals(device.origin) || !current.token.equals(device.token)) {
                    call.reject("配对已变化，已终止安装");
                    return;
                }

                // Android 8+ 需检查「允许安装未知应用」权限
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                        && !getContext().getPackageManager().canRequestPackageInstalls()) {
                    Intent permIntent = new Intent(
                        Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + getContext().getPackageName())
                    );
                    permIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    getContext().startActivity(permIntent);

                    JSObject ret = new JSObject();
                    ret.put("ok", true);
                    ret.put("needsInstallPermission", true);
                    ret.put("cached", true);
                    call.resolve(ret);
                    return;
                }

                Uri apkUri = FileProvider.getUriForFile(
                    getContext(),
                    getContext().getPackageName() + ".fileprovider",
                    targetFile
                );
                Intent installIntent = new Intent(Intent.ACTION_VIEW);
                installIntent.setDataAndType(apkUri, "application/vnd.android.package-archive");
                installIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                getContext().startActivity(installIntent);

                JSObject ret = new JSObject();
                ret.put("ok", true);
                ret.put("launched", true);
                call.resolve(ret);
            } catch (Exception e) {
                call.reject("请核对私网连接、配对状态与更新地址后重试");
            } finally {
                try {
                    if (conn != null) conn.disconnect();
                    if (tmpFile != null && tmpFile.exists()) tmpFile.delete();
                } finally {
                    DOWNLOADING.set(false);
                }
            }
        }).start();
    }

    @PluginMethod
    public void openExternalFile(PluginCall call) {
        final String urlStr = call.getString("url", "").trim();
        final String rawName = call.getString("filename", "document").trim();
        if (urlStr.isEmpty()) {
            call.reject("缺少文件下载地址");
            return;
        }
        if (!OPENING_FILE.compareAndSet(false, true)) {
            call.reject("正在下载上一个文件，请稍候");
            return;
        }
        new Thread(() -> {
            HttpURLConnection conn = null;
            File tmpFile = null;
            try {
                AgentChatPairing device = AgentChatVaultPlugin.read(getContext());
                URL url = device.mobileFileUrl(urlStr);
                AgentChatPairing.requirePrivate(InetAddress.getAllByName(url.getHost()));

                File dir = new File(getContext().getCacheDir(), "shared_docs");
                if (!dir.exists() && !dir.mkdirs()) {
                    call.reject("无法创建文档缓存目录");
                    return;
                }
                String safeName = sanitizeFilename(rawName);
                String mime = guessMimeType(safeName);
                // A previous external-app URI grant must not refer to a new document.
                String unique = java.util.UUID.randomUUID().toString();
                File targetFile = new File(dir, unique + "-" + safeName);
                tmpFile = new File(dir, unique + ".tmp");

                conn = (HttpURLConnection) url.openConnection();
                device.prepareFileDownload(conn);

                int status = conn.getResponseCode();
                if (status == 403) {
                    call.reject("电脑端尚未授予此空间的「下载预览」权限，请在电脑「远程手机控制 → 修改权限」中勾选允许下载后重试");
                    return;
                }
                if (status == 401) {
                    call.reject("手机授权已失效，请重新配对");
                    return;
                }
                if (status != 200) {
                    call.reject("下载文件失败（HTTP " + status + "）");
                    return;
                }

                long total = conn.getContentLength();
                if (total > MAX_DOC_BYTES) {
                    call.reject("文件超过 100 MB 安全上限，请在电脑端直接查看");
                    return;
                }

                long downloaded = 0;
                try (InputStream in = new BufferedInputStream(conn.getInputStream());
                     FileOutputStream out = new FileOutputStream(tmpFile)) {
                    byte[] buf = new byte[32768];
                    int n;
                    while ((n = in.read(buf)) != -1) {
                        downloaded += n;
                        if (downloaded > MAX_DOC_BYTES) {
                            call.reject("文件超过 100 MB 安全上限");
                            return;
                        }
                        out.write(buf, 0, n);
                    }
                    out.flush();
                }

                AgentChatPairing current = AgentChatVaultPlugin.read(getContext());
                if (!current.origin.equals(device.origin) || !current.token.equals(device.token)
                        || (total >= 0 && downloaded != total)) {
                    call.reject("授权已变更或文件下载不完整，请重试");
                    return;
                }
                if (!tmpFile.renameTo(targetFile)) {
                    call.reject("保存临时文档失败");
                    return;
                }
                tmpFile = null;

                // 清理较早的缓存文档，最多保留最近 10 份
                File[] cached = dir.listFiles();
                if (cached != null && cached.length > 10) {
                    java.util.Arrays.sort(cached, (a, b) -> Long.compare(b.lastModified(), a.lastModified()));
                    for (int i = 10; i < cached.length; i++) {
                        if (cached[i].isFile()) cached[i].delete();
                    }
                }

                Uri docUri = FileProvider.getUriForFile(
                    getContext(),
                    getContext().getPackageName() + ".fileprovider",
                    targetFile
                );
                Intent viewIntent = new Intent(Intent.ACTION_VIEW);
                viewIntent.setDataAndType(docUri, mime);
                viewIntent.setClipData(ClipData.newRawUri("document", docUri));
                viewIntent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);

                Intent chooser = Intent.createChooser(viewIntent, "选择应用打开（如 WPS）");
                chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                getContext().startActivity(chooser);

                JSObject ret = new JSObject();
                ret.put("ok", true);
                ret.put("filename", safeName);
                ret.put("size", downloaded);
                ret.put("mimeType", mime);
                call.resolve(ret);
            } catch (android.content.ActivityNotFoundException e) {
                call.reject("手机上未找到可打开此类文件的应用（建议安装 WPS Office）");
            } catch (SecurityException e) {
                call.reject(e.getMessage() != null ? e.getMessage() : "安全校验未通过");
            } catch (Exception e) {
                call.reject("下载或打开文件失败，请检查私网连接和文件类型");
            } finally {
                try {
                    if (conn != null) conn.disconnect();
                    if (tmpFile != null && tmpFile.exists()) tmpFile.delete();
                } finally {
                    OPENING_FILE.set(false);
                }
            }
        }).start();
    }

    private static String sanitizeFilename(String raw) {
        String base = raw.replace("\\", "/");
        int slash = base.lastIndexOf('/');
        if (slash >= 0) base = base.substring(slash + 1);
        base = base.replaceAll("[\\r\\n\\t:*?\"<>|]", "_").trim();
        base = base.replaceAll("[\\p{Cc}\\p{Cf}]", "_");
        while (base.startsWith(".")) base = base.substring(1);
        if (base.isEmpty()) base = "document";
        if (base.length() > 120) {
            int dot = base.lastIndexOf('.');
            if (dot > 0 && base.length() - dot <= 12) {
                base = base.substring(0, 108) + base.substring(dot);
            } else {
                base = base.substring(0, 120);
            }
        }
        return base;
    }

    private static String guessMimeType(String filename) {
        int dot = filename.lastIndexOf('.');
        String ext = dot >= 0 ? filename.substring(dot + 1).toLowerCase(Locale.ROOT) : "";
        switch (ext) {
            case "docx": return "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
            case "doc": return "application/msword";
            case "xlsx": return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
            case "xls": return "application/vnd.ms-excel";
            case "pptx": return "application/vnd.openxmlformats-officedocument.presentationml.presentation";
            case "ppt": return "application/vnd.ms-powerpoint";
            case "pdf": return "application/pdf";
            case "md":
            case "txt":
            case "log":
            case "py":
            case "js":
            case "json":
            case "yaml":
            case "yml":
            case "sql": return "text/plain";
            case "csv": return "text/csv";
            case "html":
            case "htm": return "text/plain";
            case "png": return "image/png";
            case "jpg":
            case "jpeg": return "image/jpeg";
            case "webp": return "image/webp";
            case "zip": return "application/zip";
            default:
                String guessed = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext);
                if (guessed != null && (guessed.startsWith("audio/") || guessed.startsWith("video/")
                        || guessed.startsWith("image/") && !guessed.contains("svg"))) return guessed;
                throw new SecurityException("此类型不支持转交外部应用，请在电脑端查看");
        }
    }

    private void emitProgress(long downloaded, long total) {
        JSObject prog = new JSObject();
        prog.put("downloaded", downloaded);
        prog.put("total", total);
        prog.put("percent", total > 0 ? (int) Math.min(100, (downloaded * 100L) / total) : -1);
        notifyListeners("updateProgress", prog);
    }

    private static String sha256OfFile(File f) throws Exception {
        MessageDigest md = MessageDigest.getInstance("SHA-256");
        try (InputStream in = new BufferedInputStream(new FileInputStream(f))) {
            byte[] buf = new byte[32768];
            int n;
            while ((n = in.read(buf)) != -1) {
                md.update(buf, 0, n);
            }
        }
        return bytesToHex(md.digest());
    }

    private static String bytesToHex(byte[] bytes) {
        StringBuilder sb = new StringBuilder(bytes.length * 2);
        for (byte b : bytes) {
            sb.append(String.format(Locale.ROOT, "%02x", b & 0xff));
        }
        return sb.toString();
    }
}
