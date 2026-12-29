package com.cc.agentchat.mobile;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.util.Arrays;
import java.util.Locale;
import javax.crypto.Cipher;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** One authenticated record. Neither the device token nor a pending pair can change origins. */
final class AgentChatPairing {
    static final String APK_PATH = "/api/mobile/v1/app-update/apk";
    private static final byte[] AAD = "com.cc.agentchat.mobile.pairing.v1".getBytes(StandardCharsets.US_ASCII);
    private static final int NONCE_BYTES = 12;
    final String origin;
    final String token;
    final String pairSecret;

    AgentChatPairing(String origin, String token, String pairSecret) {
        if (origin.isEmpty() && (!token.isEmpty() || !pairSecret.isEmpty())) {
            throw new IllegalArgumentException("缺少已配对入口");
        }
        this.origin = origin.isEmpty() ? "" : canonicalOrigin(origin);
        if (!token.matches("[A-Za-z0-9_-]{0,160}") || !pairSecret.matches("[A-Za-z0-9_-]{0,130}")
                || (!token.isEmpty() && !pairSecret.isEmpty())) {
            throw new IllegalArgumentException("凭据格式错误");
        }
        this.token = token;
        this.pairSecret = pairSecret;
    }

    static AgentChatPairing fromLegacy(String origin, String token, String secret) {
        // A pending pair supersedes an older device token. No destination means re-pair.
        if (origin.isEmpty()) return new AgentChatPairing("", "", "");
        return new AgentChatPairing(origin, secret.isEmpty() ? token : "", secret);
    }

    static String canonicalOrigin(String origin) {
        URI uri = URI.create(origin);
        String host = uri.getHost();
        int port = uri.getPort();
        if (!"https".equalsIgnoreCase(uri.getScheme()) || host == null || origin.length() > 256
                || !host.matches("[A-Za-z0-9.-]+") || host.endsWith(".")
                || port == 0 || port > 65535 || uri.getRawUserInfo() != null
                || !uri.getRawPath().isEmpty() || uri.getRawQuery() != null || uri.getRawFragment() != null
                || !uri.getRawAuthority().equalsIgnoreCase(host + (port < 0 ? "" : ":" + port))) {
            throw new IllegalArgumentException("请输入有效的 HTTPS 私网入口");
        }
        return "https://" + host.toLowerCase(Locale.ROOT) + (port < 0 || port == 443 ? "" : ":" + port);
    }

    URL apkUrl(String requested) throws IOException {
        if (token.isEmpty() || !requested.equals(origin + APK_PATH)) {
            throw new SecurityException("更新地址与已配对的电脑不一致");
        }
        return new URL(origin + APK_PATH);
    }

    URL mobileFileUrl(String requested) throws IOException {
        if (token.isEmpty() || requested == null || !requested.startsWith(origin + "/api/mobile/v1/spaces/")) {
            throw new SecurityException("文件地址与已配对的电脑不一致");
        }
        URI uri = URI.create(requested);
        String reqOrigin = canonicalOrigin(uri.getScheme() + "://" + uri.getRawAuthority());
        if (!reqOrigin.equals(origin) || uri.getRawUserInfo() != null || uri.getRawFragment() != null
                || requested.length() > 4096) {
            throw new SecurityException("文件地址来源不受信任");
        }
        String rawPath = uri.getRawPath();
        if (rawPath == null || rawPath.contains("..")
                || !(rawPath.matches("^/api/mobile/v1/spaces/room_[a-f0-9]+/artifacts/av_[a-f0-9]+$")
                     || rawPath.matches("^/api/mobile/v1/spaces/room_[a-f0-9]+/workspace-file/download$")
                     || rawPath.matches("^/api/mobile/v1/spaces/room_[a-f0-9]+/export$"))) {
            throw new SecurityException("仅允许从已配对电脑下载空间成果文件");
        }
        return new URL(requested);
    }

    void prepareDownload(HttpURLConnection conn) throws IOException {
        apkUrl(conn.getURL().toExternalForm());
        conn.setRequestMethod("GET");
        conn.setConnectTimeout(25000);
        conn.setReadTimeout(90000);
        conn.setInstanceFollowRedirects(false);
        conn.setUseCaches(false);
        conn.setRequestProperty("Authorization", "Bearer " + token);
        conn.setRequestProperty("X-AgentChat-Native", "1");
        conn.setRequestProperty("X-AgentChat-Mobile", "1");
    }

    void prepareFileDownload(HttpURLConnection conn) throws IOException {
        mobileFileUrl(conn.getURL().toExternalForm());
        conn.setRequestMethod("GET");
        conn.setConnectTimeout(25000);
        conn.setReadTimeout(90000);
        conn.setInstanceFollowRedirects(false);
        conn.setUseCaches(false);
        conn.setRequestProperty("Authorization", "Bearer " + token);
        conn.setRequestProperty("X-AgentChat-Native", "1");
        conn.setRequestProperty("X-AgentChat-Mobile", "1");
    }

    static void requirePrivate(InetAddress[] addresses) {
        if (addresses.length == 0) throw new SecurityException("私网入口未解析");
        for (InetAddress address : addresses) {
            byte[] ip = address.getAddress();
            boolean tailnet = ip.length == 4 && ip[0] == 100 && (ip[1] & 0xc0) == 0x40;
            boolean ula = ip.length == 16 && (ip[0] & 0xfe) == 0xfc;
            if (!((ip.length == 4 && address.isSiteLocalAddress()) || tailnet || ula)) {
                throw new SecurityException("更新入口不在已允许的私网");
            }
        }
    }

    static void requireUpdate(String expectedVersion, long expectedCode, long installedCode, String id,
                              String candidateVersion, long candidateCode, boolean debug,
                              byte[] signer, byte[] currentSigner) {
        if (!"com.cc.agentchat.mobile".equals(id) || debug || candidateCode <= installedCode
                || candidateCode != expectedCode || !expectedVersion.equals(candidateVersion)
                || !expectedVersion.matches("[1-9][0-9]{0,2}(?:[.](?:0|[1-9][0-9]?)){3}")
                || signer == null || signer.length == 0 || !Arrays.equals(signer, currentSigner)) {
            throw new SecurityException("安装包签名、包名或版本不符合更新要求");
        }
        long code = 0;
        for (String piece : expectedVersion.split("[.]")) code = 100 * code + Long.parseLong(piece);
        if (code != expectedCode) throw new SecurityException("安装包版本代码不一致");
    }

    byte[] seal(SecretKey key) throws GeneralSecurityException, IOException {
        ByteArrayOutputStream plain = new ByteArrayOutputStream();
        try (DataOutputStream out = new DataOutputStream(plain)) {
            out.writeUTF(origin);
            out.writeUTF(token);
            out.writeUTF(pairSecret);
        }
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.ENCRYPT_MODE, key);
        cipher.updateAAD(AAD);
        if (cipher.getIV().length != NONCE_BYTES) throw new GeneralSecurityException("IV");
        ByteArrayOutputStream sealed = new ByteArrayOutputStream();
        sealed.write(cipher.getIV());
        sealed.write(cipher.doFinal(plain.toByteArray()));
        return sealed.toByteArray();
    }

    static AgentChatPairing open(SecretKey key, byte[] data) throws GeneralSecurityException, IOException {
        if (data.length < NONCE_BYTES + 16 || data.length > 2048) throw new IOException("配对记录无效");
        Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
        cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(128, Arrays.copyOf(data, NONCE_BYTES)));
        cipher.updateAAD(AAD);
        byte[] clear = cipher.doFinal(data, NONCE_BYTES, data.length - NONCE_BYTES);
        try (DataInputStream in = new DataInputStream(new ByteArrayInputStream(clear))) {
            AgentChatPairing result = new AgentChatPairing(in.readUTF(), in.readUTF(), in.readUTF());
            if (in.read() != -1) throw new IOException("配对记录无效");
            return result;
        }
    }
}
