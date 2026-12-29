package com.cc.agentchat.mobile;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;
import java.io.IOException;
import java.net.InetAddress;
import java.net.URI;
import java.security.GeneralSecurityException;
import java.security.KeyStore;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;

/** A single commit swaps Capacitor 6's legacy values for one sealed, origin-bound record. */
@CapacitorPlugin(name = "AgentChatVault")
public final class AgentChatVaultPlugin extends Plugin {
    private static final String ALIAS = "com.cc.agentchat.mobile.pairing.v1";
    private static final String RECORD = "ac_native_sealed_v1";
    private static final String ORIGIN = "ac_native_origin";
    private static final String TOKEN = "ac_native_token";
    private static final String PAIR = "ac_native_pair_secret";

    private static SecretKey key(boolean create) throws GeneralSecurityException, IOException {
        KeyStore store = KeyStore.getInstance("AndroidKeyStore");
        store.load(null);
        if (store.containsAlias(ALIAS)) return (SecretKey) store.getKey(ALIAS, null);
        if (!create) throw new GeneralSecurityException("设备密钥不可用");
        KeyGenerator gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
        gen.init(new KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .setRandomizedEncryptionRequired(true)
            .build());
        return gen.generateKey();
    }

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences("CapacitorStorage", Context.MODE_PRIVATE);
    }

    private static void write(SharedPreferences prefs, AgentChatPairing data)
            throws GeneralSecurityException, IOException {
        SecretKey key = key(true);
        byte[] sealed = data.seal(key);
        AgentChatPairing.open(key, sealed); // No migration unless this device can open the new record.
        if (!prefs.edit().remove(ORIGIN).remove(TOKEN).remove(PAIR)
                .putString(RECORD, Base64.encodeToString(sealed, Base64.NO_WRAP)).commit()) {
            throw new IOException("无法保存配对记录");
        }
    }

    static synchronized AgentChatPairing read(Context context) throws GeneralSecurityException, IOException {
        SharedPreferences prefs = prefs(context);
        if (prefs.contains(RECORD)) {
            return AgentChatPairing.open(key(false), Base64.decode(prefs.getString(RECORD, ""), Base64.NO_WRAP));
        }
        String origin = prefs.getString(ORIGIN, "");
        String secret = prefs.getString(PAIR, "");
        String token = prefs.getString(TOKEN, "");
        AgentChatPairing data = AgentChatPairing.fromLegacy(origin, token, secret);
        if (prefs.contains(ORIGIN) || prefs.contains(TOKEN) || prefs.contains(PAIR)) write(prefs, data);
        return data;
    }

    @PluginMethod
    public void loadPairing(PluginCall call) {
        try {
            AgentChatPairing data = read(getContext());
            JSObject out = new JSObject();
            out.put("origin", data.origin);
            out.put("token", data.token);
            out.put("pairSecret", data.pairSecret);
            call.resolve(out);
        } catch (Exception e) {
            call.reject("设备无法读取安全配对记录。请检查系统密钥库，或重新扫码配对。");
        }
    }

    @PluginMethod
    public void verifyPrivate(PluginCall call) {
        new Thread(() -> {
            try {
                String origin = AgentChatPairing.canonicalOrigin(call.getString("origin", ""));
                AgentChatPairing.requirePrivate(InetAddress.getAllByName(URI.create(origin).getHost()));
                call.resolve();
            } catch (Exception e) {
                call.reject("无法确认私网地址，请检查 Tailscale 或局域网连接。");
            }
        }, "AgentChat-private-endpoint").start();
    }

    @PluginMethod
    public void beginPairing(PluginCall call) {
        try {
            // Never carry a bearer token across endpoint changes.
            String origin = AgentChatPairing.canonicalOrigin(call.getString("origin", ""));
            synchronized (AgentChatVaultPlugin.class) {
                write(prefs(getContext()), new AgentChatPairing(origin, "", ""));
            }
            call.resolve();
        } catch (Exception e) {
            call.reject("无法安全保存电脑入口，请检查设备密钥库。");
        }
    }

    @PluginMethod
    public void savePairing(PluginCall call) {
        try {
            synchronized (AgentChatVaultPlugin.class) {
                String origin = AgentChatPairing.canonicalOrigin(call.getString("origin", ""));
                if (!read(getContext()).origin.equals(origin)) {
                    call.reject("电脑入口已切换，请重新配对。");
                    return;
                }
                write(prefs(getContext()), new AgentChatPairing(origin,
                    call.getString("token", ""), call.getString("pairSecret", "")));
            }
            call.resolve();
        } catch (Exception e) {
            call.reject("设备无法安全保存配对凭据，请检查系统密钥库。");
        }
    }
}
