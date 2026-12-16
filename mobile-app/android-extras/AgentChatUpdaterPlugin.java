package com.cc.agentchat.mobile;

import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;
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
import java.util.Iterator;
import java.util.Locale;

@CapacitorPlugin(name = "AgentChatUpdater")
public class AgentChatUpdaterPlugin extends Plugin {

    private static final long MAX_APK_BYTES = 80L * 1024L * 1024L;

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
            call.resolve(ret);
        } catch (Exception e) {
            call.reject("读取当前版本号失败: " + e.getMessage());
        }
    }

    @PluginMethod
    public void downloadAndInstall(PluginCall call) {
        final String urlStr = call.getString("url", "").trim();
        final String expectedSha = call.getString("expectedSha256", "").trim().toLowerCase(Locale.ROOT);
        final String rawName = call.getString("fileName", "AgentChat-update.apk").trim();
        final JSObject headersObj = call.getObject("headers", new JSObject());

        if (!urlStr.startsWith("https://")) {
            call.reject("仅允许通过 HTTPS 下载更新包");
            return;
        }
        if (!expectedSha.matches("^[0-9a-f]{64}$")) {
            call.reject("缺少有效的 SHA-256 校验指纹，已拒绝安装");
            return;
        }

        final String safeName = rawName.replaceAll("[^A-Za-z0-9._-]", "_");
        final String finalName = safeName.endsWith(".apk") ? safeName : (safeName + ".apk");

        new Thread(() -> {
            HttpURLConnection conn = null;
            File tmpFile = null;
            try {
                File dir = new File(getContext().getCacheDir(), "updates");
                if (!dir.exists() && !dir.mkdirs()) {
                    call.reject("无法创建应用内更新缓存目录");
                    return;
                }
                File targetFile = new File(dir, finalName);

                // 如果同版本已下载且 SHA-256 校验通过（例如刚授权完安装未知应用返回），免重复下载直接安装
                boolean alreadyValid = targetFile.isFile() && sha256OfFile(targetFile).equals(expectedSha);
                if (!alreadyValid) {
                    tmpFile = new File(dir, finalName + ".tmp");
                    if (tmpFile.exists()) tmpFile.delete();

                    URL url = new URL(urlStr);
                    conn = (HttpURLConnection) url.openConnection();
                    conn.setRequestMethod("GET");
                    conn.setConnectTimeout(25000);
                    conn.setReadTimeout(90000);
                    conn.setInstanceFollowRedirects(true);
                    Iterator<String> keys = headersObj.keys();
                    while (keys.hasNext()) {
                        String k = keys.next();
                        String v = headersObj.getString(k);
                        if (v != null && !v.isEmpty()) {
                            conn.setRequestProperty(k, v);
                        }
                    }

                    int status = conn.getResponseCode();
                    if (status != 200) {
                        call.reject("下载更新包失败（HTTP " + status + "）");
                        return;
                    }

                    long total = conn.getContentLengthLong();
                    if (total > MAX_APK_BYTES) {
                        call.reject("更新包体积超出安全上限");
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
                            if (downloaded > MAX_APK_BYTES) {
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
                    if (!actualSha.equals(expectedSha)) {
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
                call.reject("更新失败: " + (e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName()));
            } finally {
                if (conn != null) conn.disconnect();
                if (tmpFile != null && tmpFile.exists()) tmpFile.delete();
            }
        }).start();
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
