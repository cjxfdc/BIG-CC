package com.cc.agentchat.mobile;

import android.os.Bundle;
import com.getcapacitor.BridgeActivity;

public class MainActivity extends BridgeActivity {
    @Override
    public void onCreate(Bundle savedInstanceState) {
        registerPlugin(AgentChatVaultPlugin.class);
        registerPlugin(AgentChatUpdaterPlugin.class);
        super.onCreate(savedInstanceState);
    }
}
