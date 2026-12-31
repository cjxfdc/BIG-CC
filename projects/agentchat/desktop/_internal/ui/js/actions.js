// Semantic CSP-safe event delegation: action names select trusted handlers; IDs/paths are parsed as data.
(() => {
  function arg(node, type, index) {
    return JSON.parse(node.getAttribute('data-ac-' + type + '-' + index));
  }
  function tag(node) {
    return node.getAttribute('data-ac-arg') || '';
  }

  const MORE_MENU = {
    invite: () => openInvite(),
    tasks: () => toggleDrawer(),
    guard: () => openGuardModal(),
    workboard: () => openWorkboard(),
    artifacts: () => openArtifacts(),
    finalAudit: () => openFinalDeliveryAudit(),
    reenterDiscussion: () => reenterDiscussion(),
    search: () => openSearchModal(),
    tts: () => toggleTTS(),
    export: () => exportMd(),
    dirs: () => openDirModal(),
    done: () => toggleCurrentRoomDone(),
    pin: () => toggleRoomPin(null, currentRoom),
    archive: () => archiveCurrentRoom(),
  };

  const BRIDGE_MORE = {
    probe: () => probeCurrentAgent(),
    log: () => viewBridgeLog(),
    rotateToken: () => rotateMemberToken(brAgentId),
    remove: () => removeCurrentMember(),
  };

  const QUICK_AT = {
    member: (el) => insertMention(el.dataset.mname),
    all: () => insertMention('all'),
    pipe: () => openPipeModal(),
    checkpoint: () => openCpModal(),
    tpl: () => toggleTplBar(),
    end: () => endRoomSession(),
  };

  const actions = {
    // Collaboration & wizard
    exitDiscussionAndStart() { exitDiscussionAndStart(true); },
    requestCollaborationPlan() { requestCollaborationPlan(); },
    openCollaborationEditor() { openCollaborationEditor(); },
    openWizardForCurrentMembers() { openWizardForCurrent(3); },
    openWizardForCurrent() { openWizardForCurrent(); },
    connectDiscussionLead() { connectDiscussionLead(); },
    retryCollaborationWake() { retryCollaborationWake(); },
    reenterDiscussion() { reenterDiscussion(); },
    showCollaborationAssignments() { showCollaborationAssignments(); },
    addCollaborationTask() { addCollaborationTask(); },
    saveCollaborationDraft() { saveCollaborationEditor(false); },
    confirmCollaborationDispatch() { saveCollaborationEditor(true); },

    // Navigation & sidebar
    openNewRoom() { openNewRoom(); },
    openMatrix() { openMatrix(); },
    openInbox() { openInbox(); },
    openInboxStopBubble(event) { event.stopPropagation(); openInbox(); },
    openMobileAdmin() { openMobileAdmin(); },
    renderRooms() { renderRooms(); },
    openCommandPalette() { openCommandPalette(); },
    openTokenMonitorApp() { openTokenMonitorApp(); },
    openWizard() { openWizard(); },
    refreshLocalClients() { refreshLocalClients(false); },
    toggleGlobalPause() { toggleGlobalPause(); },
    openSettingsModal() { openSettingsModal(); },
    closeSideDrawer() { closeSideDrawer(); },
    toggleSidebar() { toggleSidebar(); },
    switchRoom() { switchRoom(arg(this, 'click', 0)); },
    toggleRoomPin(event) { toggleRoomPin(event, arg(this, 'click', 0)); },
    openCurrentRoomEdit(event) { openRoomEdit(event, currentRoom); },
    openRoomEditById(event) { openRoomEdit(event, arg(this, 'click', 0)); },
    toggleGroup() { toggleGroup(this.dataset.grp); },
    toggleArchSec() { toggleArchSec(); },

    // Header menus & room controls
    toggleMembersPop(event) { toggleMembersPop(event); },
    openGuardModal() { openGuardModal(); },
    toggleRoomPause() { toggleRoomPause(); },
    toggleTeamPanel() { toggleTeamPanel(); },
    toggleDrawer() { toggleDrawer(); },
    openWorkboard() { openWorkboard(); },
    openArtifacts() { openArtifacts(); },
    openInvite() { openInvite(); },
    toggleMoreMenu(event) { toggleMoreMenu(event); },
    moreMenu() { closeMoreMenu(); MORE_MENU[tag(this)]?.(); },
    toggleMembersBarFold() { toggleMembersBarFold(); },
    openDirModal() { openDirModal(); },
    openDesktopUpdates() { openDesktopUpdates(); },
    onChipClick(event) { onChipClick(event, arg(this, 'click', 0)); },
    pickMemberFromPop(event) { closeMembersPop(); onChipClick(event, arg(this, 'click', 0)); },
    openInviteFromMembersPop() { closeMembersPop(); openInvite(); },
    startRoomDraftParallel() { startRoomDraft(false); },
    startRoomDraftSerial() { startRoomDraft(true); },
    cancelPipeline() { cancelPipeline(); },

    // Feed, messages & composer
    loadEarlier() { loadEarlier(); },
    clearReply() { clearReply(); },
    selectOnceSettings() { selectSettings('once'); },
    selectBridgeAgentSettings() { selectSettings(brAgentId); },
    selectWorkbenchJobSettings() { selectSettings(wbState.job.jobId, wbState.job); },
    toggleQuickAtPop(event) { toggleQuickAtPop(event); },
    quickAtAction() { closeQuickAtPop(); QUICK_AT[tag(this)]?.(this); },
    pickAttachments() { pickAttachments(tag(this)); },
    removePendingAttach() { removePendingAttach(arg(this, 'click', 0), arg(this, 'click', 1)); },
    noopClick() { return false; },
    send() { send(); },
    copyCodeBlock() { copyCodeBlock(this); },
    openLocalFile() { openLocalFile(arg(this, 'click', 0), false); },
    revealLocalFile() { openLocalFile(arg(this, 'click', 0), true); },
    jumpToMsg() { jumpToMsg(arg(this, 'click', 0)); },
    jumpToMsgDismissMe() { jumpToMsg(arg(this, 'click', 0)); dismissMeAlert(); },
    dismissMeAlert() { dismissMeAlert(); },
    jumpToMsgDismissDone() { jumpToMsg(arg(this, 'click', 0)); dismissDoneBar(); },
    dismissDoneBar() { dismissDoneBar(); },
    toggleLiveProgressDetails() {
      if (this.open) liveProgOpen.add(arg(this, 'toggle', 0));
      else liveProgOpen.delete(arg(this, 'toggle', 1));
    },
    setReply() { setReply(arg(this, 'click', 0)); },
    togglePin() { togglePin(arg(this, 'click', 0)); },
    msgToTask() { msgToTask(arg(this, 'click', 0)); },
    toggleReading(event) { toggleReading(this, event); },
    copyMsg() {
      const mid = arg(this, 'click', 0);
      const msg = state.messages?.find(item => item.id === mid);
      if (msg) copyMsg(this, msg.text);
      else toast('消息已变化，请刷新后再试');
    },
    recallMsg() { recallMsg(arg(this, 'click', 0)); },
    copyPinnedSummary() { copyPinnedSummary(); },
    releaseBlockedDispatch() { releaseBlockedDispatch(arg(this, 'click', 0)); },
    supplementMsgDispatch() { supplementMsgDispatch(arg(this, 'click', 0)); },
    toggleTaskCard() { toggleTaskCard(arg(this, 'click', 0)); },
    runTaskCardAction() { runTaskCardAction(arg(this, 'click', 0), arg(this, 'click', 1), arg(this, 'click', 2)); },
    openFinalDeliveryConfirm() { openFinalDeliveryConfirm(currentRoom, arg(this, 'click', 0)); },
    appendTpl() { appendTpl(arg(this, 'click', 0), arg(this, 'click', 1)); },
    delCustomTpl(event) { delCustomTpl(event, arg(this, 'click', 0)); },
    saveInputAsTpl() { saveInputAsTpl(); },
    pickAtOnMousedown(event) { event.preventDefault(); pickAt(arg(this, 'mousedown', 0)); },

    // Tasks
    clearDoneTasks() { clearDoneTasks(); },
    addTaskOnly() { addTask(false); },
    addTaskAndDispatch() { addTask(true); },
    toggleTask() { toggleTask(arg(this, 'change', 0)); },
    cycleTaskStatus() { cycleTaskStatus(arg(this, 'click', 0), arg(this, 'click', 1)); },
    dispatchTask() { dispatchTask(arg(this, 'click', 0)); },
    delTask() { delTask(arg(this, 'click', 0)); },

    // Invite & bridge config
    renderInvRoleLibrary() { renderInvRoleLibrary(); },
    updateInviteText() { updateInviteText(); },
    onInvClientChange() { onInvClientChange(); },
    onInvListenModeChange() { onInvListenModeChange(); },
    readInviteModels() { readInviteModels(); },
    registerAgentAndConnect() { registerAgent(true); },
    registerAgentOnly() { registerAgent(false); },
    launchRegisteredAgent() { launchRegisteredAgent(); },
    rotateCode() { rotateCode(); },
    copySnippet() { copySnippet(); },
    closeAll() { closeAll(); },
    switchBridgeTab() { switchBridgeTab(tag(this)); },
    syncBridgeModeUI() { syncBridgeModeUI(); },
    refreshWindowList() { refreshWindowList(); },
    bindMemberWindow() { bindMemberWindow(); },
    refreshBridgeModelCandidates() { refreshBridgeModelCandidates(true); },
    onBridgeModelSelectChange() { onBridgeModelSelectChange(); },
    checkBridgeModelCmdConflict() { checkBridgeModelCmdConflict(); },
    resetBridgeLimitsToZero() { resetBridgeLimitsToZero(); },
    bridgeMoreMenu() { closeBrMore(); BRIDGE_MORE[tag(this)]?.(); },
    wakeCurrentBridgeAgent() { wakeAgent(brAgentId); },
    wakeAgentById() { wakeAgent(arg(this, 'click', 0)); },
    openBridgeFromGuard() { closeAll(); openBridgeModal(arg(this, 'click', 0)); },
    toggleAgentPause() { toggleAgentPause(); },
    quickTogglePause() { quickTogglePause(arg(this, 'click', 0), arg(this, 'click', 1)); },
    saveAllBridgeConfig() { saveAllBridgeConfig(); },
    stopBridge() { stopBridge(); },
    startBridge() { startBridge(); },
    closeBridgeLogModal() { closeBridgeLogModal(); },
    viewBridgeLog() { viewBridgeLog(true); },
    copyBridgeLogModal() { copyBridgeLogModal(); },
    startAllBridges() { startAllBridges(); },
    startWaitingBridges() { startAllBridges(true); },
    stopAllBridges() { stopAllBridges(); },
    refresh() { refresh(); toast('已刷新进程与 Token 状态'); },

    // Modals, wizard, dirs, pipeline, checkpoint, search, room edit
    closeBackdrop(event) {
      if (event.target !== this) return;
      const mode = tag(this);
      if (mode === 'bridgeLog') closeBridgeLogModal();
      else if (mode === 'commandPalette') closeCommandPalette();
      else closeAll();
    },
    resetWizardDraft() { resetWizardDraft(); },
    wizGoto() { wizGoto(Number(tag(this))); },
    saveWizDraft() { saveWizDraft(); },
    setWizardCustomMode() { setCustomMode('w'); saveWizDraft(); },
    setNewRoomCustomMode() { setCustomMode('new'); },
    updateWizardPath() { updateWizardPath(); saveWizDraft(); },
    pickDirTo() { pickDirTo(tag(this)); },
    pickDir() { pickDir(); },
    wizStep1Next() { wizStep1Next(); },
    applyWorkPromptReplace() { applyWorkPrompt(false); },
    applyWorkPromptAppend() { applyWorkPrompt(true); },
    hideTemplatePreview() { $('#wTemplatePreview').hidden = true; },
    wizSavePromptAsTpl() { wizSavePromptAsTpl(); },
    wizStep2Next() { wizStep2Next(); },
    onWizRoleSourceChange() { onWizRoleSourceChange(); },
    onWizClientChange() { onWizClientChange(); },
    onWizListenModeChange() { onWizListenModeChange(true); readWizardModels(); },
    refreshModelsIfStale() { refreshModelsIfStale(); },
    readWizardModels() { readWizardModels(); },
    wizAddRoleAndKeep() { wizAddRole(true); },
    wizAddRoleDone() { wizAddRole(false); },
    saveWizardMember() { saveWizardMember(); },
    cancelWizardEdit() { cancelWizardEdit(); },
    wizLaunchWork() { wizLaunchWork(); },
    pickWorkPrompt() { pickWorkPrompt(arg(this, 'click', 0)); },
    setWizardLead() { setWizardLead(arg(this, 'click', 0)); },
    editWizardMember() { editWizardMember(arg(this, 'click', 0)); },
    removeWizardMember() { removeWizardMember(arg(this, 'click', 0)); },
    copyTextRaw() { copyTextRaw(wizRoles[arg(this, 'click', 0)].setupPrompt, '已复制引导词'); },
    wizQuickFillTeam() { wizQuickFillTeam(); },
    autoFillNewRoomDir() { autoFillNewRoomDir(); },
    createRoomWithTeam() { createRoomWithTeam('standard'); },
    setupFirstMember() {
      if ((state.members||[]).some(m=>m.id===this.dataset.id)) openBridgeModal(this.dataset.id);
    },
    composeFirstJob() {
      const first=(state.members||[]).find(m=>m.id===this.dataset.id);
      if (!first) return;
      const field=$('#input');
      const prefix='@'+first.name+' ';
      if (!field.value.startsWith(prefix)) {
        field.value=prefix+field.value;
        field.dispatchEvent(new Event('input',{bubbles:true}));
      }
      field.focus();
      field.setSelectionRange(field.value.length,field.value.length);
    },
    openFirstCards() { window.wtDesktop?.kit.compose(); },
    quickSetupTeamSingle() { quickSetupTeam('single'); },
    quickSetupTeamVerify() { quickSetupTeam('verify'); },
    quickSetupTeamStandard() { quickSetupTeam('standard'); },
    quickSetupTeamDuo() { quickSetupTeam('duo'); },
    toggleUiComplexity() { toggleUiComplexity(); },
    selectOnboardingScenario() { selectOnboardingScenario(arg(this, 'click', 0)); },
    openLocalDemoModal() { openLocalDemoModal('start'); },
    runLocalDemoStep() { openLocalDemoModal(arg(this, 'click', 0)); },
    fixInvalidModelJobs() { fixInvalidModelJobs(); },
    providerAction() { providerAction(this); },
    retryProviderJob() { retryProviderJob(this); },
    createRoom() { createRoom(); },
    addDir() { addDir(); },
    removeDir() { removeDir(arg(this, 'click', 0)); },
    launchPipeline() { launchPipeline(); },
    togglePipePick() { togglePipePick(arg(this, 'click', 0)); },
    requestLeadCheckpointDraft() { requestLeadCheckpointDraft(); },
    fillCpFromLead() { fillCpFromLead(); },
    saveCheckpoint() { saveCheckpoint(); },
    doSearch() { doSearch(); },
    deleteEditRoom() { deleteEditRoom(); },
    toggleArchiveEditRoom() { toggleArchiveEditRoom(); },
    saveEditRoom() { saveEditRoom(); },

    // Settings, theme & updates
    switchSetTab() { switchSetTab(Number(tag(this))); },
    applyCustomBg() { applyCustomBg(); },
    applyThemeDark() { applyTheme('dark'); },
    applyThemePreset() { applyTheme(arg(this, 'click', 0)); },
    applyFontSize() { applyFontSize(Number(tag(this))); },
    applyUiZoom() { applyUiZoom(tag(this) ? Number(tag(this)) : this.value); },
    applyBubbleWidth() { applyBubbleWidth(Number(tag(this))); },
    setUiPref() {
      const key = tag(this);
      if (key === 'sendKey') setUiPref(key, this.value);
      else if (key === 'closeToTray') setUiPref(key, this.value === 'tray');
      else setUiPref(key, this.checked);
    },
    toggleTTSFromSettings() { toggleTTSFromSettings(this.checked); },
    toggleMobileAutoStart() { window.toggleMobileAutoStart?.(this.checked); },
    rotateAllLegacyTokens() { rotateAllLegacyTokens(); },
    checkDesktopUpdate() { desktopUpdateAction('check'); },
    installDesktopUpdateNow() { desktopUpdateAction('install-now'); },
    toggleDesktopAutoUpdate() { desktopUpdateAction('preference', this.checked); },

    // Command palette, context menu & push/unknown jobs
    highlightCmdItem() { cmdIdx = arg(this, 'mouseenter', 0); highlightCmd(); },
    runCmdItem() { runCmdItem(arg(this, 'click', 0)); },
    preventDefault(event) { event.preventDefault(); },
    runCtx() { runCtx(arg(this, 'click', 0)); },
    pushCopyItem() { pushCopyItem(arg(this, 'click', 0)); },
    pushFocusItem() { pushFocusItem(arg(this, 'click', 0)); },
    pushMarkSentItem() { pushMarkSentItem(arg(this, 'click', 0)); },
    pushRenewItem() { pushRenewItem(arg(this, 'click', 0)); },
    pushConfirmExternalItem() { pushConfirmExternalItem(arg(this, 'click', 0)); },
    pushSubmitBodyItem() { pushSubmitBodyItem(arg(this, 'click', 0)); },
    pushDismissItem() { pushDismissItem(arg(this, 'click', 0)); },
    resolveUnknownJob() {
      resolveUnknownJob(arg(this, 'click', 0), arg(this, 'click', 1), arg(this, 'click', 2), tag(this));
    },
  };

  // Register at capture time so newly inserted messages need no rebinding pass.
  function bind(event) {
    const type = event.type;
    for (const node of event.composedPath()) {
      if (!(node instanceof HTMLElement || node instanceof SVGElement)) continue;
      const action = node.getAttribute('data-ac-' + type);
      if (action && Object.hasOwn(actions, action) && !node['on' + type]) {
        node['on' + type] = actions[action];
      }
    }
  }
  for (const type of ['change', 'click', 'focus', 'input', 'mousedown', 'mouseenter', 'toggle']) {
    document.addEventListener(type, bind, true);
  }
})();
