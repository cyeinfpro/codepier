"use strict";
window.CodePierProfiles = (() => {
  const scopeNames = {
    read: "读取",
    write: "写入",
    execute: "执行",
    computer: "浏览器 / 桌面",
  };
  const allScopes = ["read", "write", "execute", "computer"];
  const boundary =
    "Profile 限制连接凭据，不会将 ChatGPT 聊天或 Project 绑定为安全边界。Shell 仍受 Agent 系统账号权限控制，不是项目沙箱。";
  async function html() {
    const result = await api("/api/access-profiles");
    const cards = result.profiles
      .map(
        (p) =>
          `<div class="grant-row"><div><h3>${esc(p.label)} <span class="badge ${p.enabled ? "purple" : "neutral"}">${p.enabled ? "已启用" : "已停用"}</span></h3><p>${p.role_id ? "角色：" + esc(p.role?.label || p.role_id) + " · 新角色连接跟随当前政策" : esc(p.scopes.map((s) => scopeNames[s]).join(" / "))} · ${esc(p.all_projects ? "全部现有及未来项目" : p.projects.map((id) => S.projects.find((x) => x.id === id)?.alias || "已移除项目").join(", "))}</p><small class="mono">${esc(p.id)}</small></div><button class="btn small" data-profile-edit="${esc(p.id)}">编辑 / 停用</button></div>`,
      )
      .join("");
    return `<div id="profiles-page">${heading("访问配置", "连接权限", "", `<button class="btn primary" id="profile-create">${icon("key")}新建 Profile</button>`)}${notice(boundary, true)}<section class="panel"><div class="panel-head"><h2>可重复连接的权限身份</h2><span class="badge neutral">${result.profiles.length} / ${result.limit}</span></div><div class="panel-body"><p class="form-note">先建立例如「NewAPI Dev」「Codex Review」，再在 OAuth 或创建 PAT 时选择。名称可改，身份 ID 不变。绑定角色的新连接可动态增减权限和项目；传统固定连接仍按原 grant 上限。停用会拒绝后续调用和尚未派送的操作，已开始的任务不会自动停止。</p>${cards || empty("还没有 Profile；现有连接继续按原 grant 授权。")}</div></section><div class="actions"><button class="btn ghost" data-nav="connect">查看 MCP 连接</button></div></div>`;
  }
  function bind() {
    $("#profile-create").onclick = () => edit();
    $$("[data-profile-edit]").forEach((button) => {
      button.onclick = () => edit(button.dataset.profileEdit);
    });
  }
  async function edit(id = null) {
    const login = S.session,
      page = S.page,
      space = S.space_id,
      intent = S.modalIntent || 0;
    try {
      const saved = id
        ? await api("/api/access-profiles/" + encodeURIComponent(id))
        : null;
      const roles = (await api("/api/access-roles")).roles;
      if (
        S.session !== login ||
        S.space_id !== space ||
        S.page !== page ||
        (S.modalIntent || 0) !== intent
      )
        return;
      const key = crypto.randomUUID();
      let submission = null;
      const dialog = modal(
        saved ? "编辑访问 Profile" : "新建访问 Profile",
        `<form id="profile-form" class="profile-editor-grid"><section class="form-section"><h3>连接身份</h3><div class="field"><label for="profile-label">名称</label><input id="profile-label" name="label" required maxlength="80" autocomplete="off" value="${esc(saved?.label || "")}" placeholder="例如 NewAPI Dev / Codex Review"></div><div class="field"><label class="check"><input name="enabled" type="checkbox" ${!saved || saved.enabled ? "checked" : ""}>启用此身份</label></div><div class="field"><label for="profile-role">关联角色</label><select id="profile-role" name="role_id"><option value="">不关联（固定授权）</option>${roles.map((role) => `<option value="${esc(role.id)}" ${saved?.role_id === role.id ? "selected" : ""}>${esc(role.label)}${role.enabled ? "" : " · 已暂停"}</option>`).join("")}</select><small>关联角色不会静默转换旧 grant。改绑另一个角色会令旧角色连接失效，需要明确重新授权。</small></div></section><section class="form-section" data-fixed-policy><h3>固定授权范围</h3>${permissionsHTML(S.projects, allScopes, {})}</section><section class="form-section" data-role-policy hidden><h3>当前角色政策</h3><div data-role-summary></div><p class="form-note">角色的后续能力与项目变化会作用于已同意的角色连接。</p></section><section class="form-section form-review profile-policy-note"><h3>影响范围</h3><p class="form-note">${esc(boundary)}</p><p class="form-note">固定连接仍取首次同意与 Profile 上限的交集；角色连接跟随关联角色的最新政策，包括新增项目。停用身份不等于停止命令，重新启用也不会复活已撤销的 grant。</p><p id="profile-save-status" class="form-note" role="status"></p></section></form>`,
        `<button class="btn ghost" data-action="close-modal">取消</button><button class="btn primary" type="submit" form="profile-form">保存 Profile</button>`,
      );
      const form = $("#profile-form", dialog),
        status = $("#profile-save-status", dialog);
      if (saved) {
        $$('[name="scope"]', dialog).forEach((x) => {
          x.checked = saved.scopes.includes(x.value);
        });
        $('[name="all_projects"]', dialog).checked = saved.all_projects;
        $$('[name="project"]', dialog).forEach((x) => {
          x.checked = saved.projects.includes(x.value);
        });
      }
      CodePierAccess.bindProjects(dialog);
      const roleSelect = $("#profile-role", dialog),
        fixed = $("[data-fixed-policy]", dialog);
      const updateMode = () => {
        fixed.hidden = !!roleSelect.value;
        $("[data-role-policy]", dialog).hidden = !roleSelect.value;
        $("[data-role-summary]", dialog).innerHTML = roleSelect.value
          ? CodePierAccess.roleSummary(
              roles.find((role) => role.id === roleSelect.value),
            )
          : "";
      };
      roleSelect.onchange = updateMode;
      updateMode();
      form.onsubmit = (event) => {
        event.preventDefault();
        busy($('button[type="submit"]', dialog), async () => {
          if (!form.reportValidity()) return;
          const body = {
            label: form.elements.label.value,
            enabled: form.elements.enabled.checked,
            role_id: roleSelect.value || null,
            ...(roleSelect.value
              ? {
                  scopes: saved?.scopes || ["read"],
                  projects: saved && !saved.all_projects ? saved.projects : [],
                  all_projects: saved?.all_projects || false,
                }
              : {
                  scopes: $$('[name="scope"]:checked', fixed).map(
                    (x) => x.value,
                  ),
                  ...CodePierAccess.selection(fixed),
                }),
            ...(saved
              ? { expected_version: saved.version }
              : { idempotency_key: key }),
          };
          const signature = JSON.stringify(body);
          if (submission?.uncertain && submission.signature !== signature) {
            status.textContent =
              "上次请求尚需核对。请恢复原输入后重试，或先刷新 Profile 列表核对；不能改用新参数重发。";
            return;
          }
          if (!submission || submission.signature !== signature)
            submission = { signature, body, uncertain: false };
          const controls = $$("input,select", form),
            disabled = controls.map((x) => x.disabled);
          controls.forEach((x) => {
            x.disabled = true;
          });
          status.textContent = "正在保存…";
          try {
            await api(
              "/api/access-profiles" + (id ? "/" + encodeURIComponent(id) : ""),
              {
                method: id ? "PUT" : "POST",
                body: JSON.stringify(submission.body),
              },
            );
            if (
              S.session !== login ||
              S.space_id !== space ||
              S.page !== page ||
              !dialog.isConnected
            )
              return;
            closeModal(dialog);
            toast(
              "Profile 已保存；角色政策对角色连接生效，旧固定授权不自动转换",
            );
            if (S.page === page) await renderPage(false);
          } catch (error) {
            const ambiguous =
              error.status >= 500 ||
              error.status === 408 ||
              error.code === "NETWORK_UNCERTAIN";
            submission.uncertain =
              ambiguous ||
              ["IDEMPOTENCY_CONFLICT", "IDEMPOTENCY_RESPONSE_EXPIRED"].includes(
                error.code,
              );
            if (S.session === login && dialog.isConnected)
              status.textContent = ambiguous
                ? "保存结果待确认。先刷新 Profile 列表；如需重试，请使用原请求。"
                : error.message;
          } finally {
            if (S.session === login && dialog.isConnected)
              controls.forEach((x, i) => {
                x.disabled = disabled[i];
              });
          }
        });
      };
    } catch (error) {
      if (S.session === login) toast(error.message, true);
    }
  }
  function selectorHTML(profiles) {
    return `<div class="field"><label for="access-profile-selector">访问配置</label><select id="access-profile-selector" name="access_profile"><option value="">手动选择权限</option>${profiles.map((p) => `<option value="${esc(p.id)}" ${p.enabled ? "" : "disabled"}>${esc(p.label)}${p.enabled ? "" : " · 已停用"}</option>`).join("")}</select><small>为已有连接增加权限时，请选择原来的访问配置。</small></div>`;
  }
  function bindSelector(
    dialog,
    profiles,
    requested = allScopes,
    defaults = {},
  ) {
    const select = $("#access-profile-selector", dialog),
      fields = $("[data-profile-permissions]", dialog);
    const roleScope = "codepier.role_access",
      roleOnly = requested.length === 1 && requested[0] === roleScope;
    const selectable = (defaults.oauth?.selectable || requested).filter((s) => allScopes.includes(s));
    $$("option", select).forEach((option) => {
      const p = profiles.find((x) => x.id === option.value);
      if (p && roleOnly && (!p.role_id || !p.role?.enabled))
        option.disabled = true;
    });
    const update = () => {
      const profile = profiles.find((p) => p.id === select.value);
      if (profile?.role_id && requested.includes(roleScope)) {
        fields.innerHTML =
          CodePierAccess.roleSummary(profile.role) +
          `<label class="check"><input type="checkbox" name="confirm_dynamic_role">我同意连接跟随角色权限，包括未来新增的能力和项目。</label><label class="check"><input type="checkbox" name="confirm_external_mcp">同时允许此角色使用已审阅并授权的外部 MCP 帐户与工具，包括后续明确配置到角色的外部能力。</label><p class="form-note">外部帐户须先在 MCP 网关连接。此选项不会共享其他人的私有帐户，可随时在网关撤回。</p>`;
      } else if (roleOnly) {
        fields.innerHTML =
          '<p class="form-note">请选择已启用并关联角色的 Profile。</p>';
      } else if (!profile) {
        fields.innerHTML = permissionsHTML(
          S.projects,
          selectable,
          defaults,
        );
      } else {
        const projects = S.projects.filter(
          (p) => profile.all_projects || profile.projects.includes(p.id),
        );
        const scopes = selectable.filter((s) => profile.scopes.includes(s));
        fields.innerHTML = permissionsHTML(projects, scopes, {
          oauth: defaults.oauth,
          all_projects: false,
        });
        if (!profile.all_projects) {
          $('[name="all_projects"]', fields).closest("label").hidden = true;
          $('[name="all_projects"]', fields).disabled = true;
          $$('[name="project"]', fields).forEach((x) => {
            x.checked = true;
          });
        }
        // Computer is deliberately NOT prechecked, even for a desktop profile.
        fields.insertAdjacentHTML(
          "beforeend",
          `<p class="form-note">权限上限：${esc(profile.label)} · 版本 ${profile.version}。可缩小本次连接的权限。</p>`,
        );
      }
      uiLabelFields(fields);
      CodePierAccess.bindProjects(dialog);
    };
    select.addEventListener("change", update);
    update();
    return () => {
      if (!select.value) {
        if (roleOnly) throw new Error("请选择角色身份并明确同意持续授权");
        return {};
      }
      const profile = profiles.find((p) => p.id === select.value);
      if (!profile) throw new Error("Profile 已变化，请重新打开授权页面");
      if (profile.role_id && requested.includes(roleScope)) {
        if (!profile.role?.enabled) throw new Error("角色已暂停，请重新读取");
        if (!$('[name="confirm_dynamic_role"]', fields)?.checked)
          throw new Error("请明确同意角色未来的能力和项目变更");
        return {
          profile_id: profile.id,
          profile_version: profile.version,
          role_version: profile.role.version,
          authorization_mode: "role",
          confirm_dynamic_role: true,
          confirm_external_mcp: !!$('[name="confirm_external_mcp"]', fields)
            ?.checked,
          scopes: [roleScope],
          projects: [],
          all_projects: false,
        };
      }
      if (roleOnly) throw new Error("该 Profile 尚未绑定角色");
      return { profile_id: profile.id, profile_version: profile.version };
    };
  }
  function previewHTML(r) {
    const mode =
      {
        fixed: "固定授权",
        fixedProfile: "固定访问配置",
        role: "角色授权",
      }[r.grant.mode] || r.grant.mode;
    const state =
      {
        active: "有效",
        revoked: "已撤销",
        expired: "已过期",
        pending: "等待连接完成",
        paused: "角色已暂停",
        blocked: "当前已阻止",
        refresh_required: "等待客户端刷新凭据",
        unavailable: "没有可用凭据",
      }[r.grant.state] || r.grant.state;
    return `<div data-access-preview><dl class="kv"><dt>连接持有人</dt><dd>${esc(r.owner.label)}</dd><dt>当前空间</dt><dd>${esc(r.space.label)}</dd><dt>连接</dt><dd>${esc(r.grant.label)}</dd><dt>授权模式</dt><dd>${esc(mode)}</dd><dt>状态 / 到期</dt><dd>${esc(state)} · ${r.grant.expires_at ? esc(timeText(r.grant.expires_at)) : "尚无有效凭据"}${r.grant.revoked ? " · 已撤销" : ""}</dd>${r.profile ? `<dt>访问配置</dt><dd>${esc(r.profile.label)}</dd>` : ""}${r.role ? `<dt>角色</dt><dd>${esc(r.role.label)}</dd>` : ""}</dl>${r.grant.reason?.message ? notice(esc(r.grant.reason.message)) : ""}${notice("以下是当前面板权限，电脑上的限制在调用时检查。")}${
      r.projects
        .map(
          (p) =>
            `<section class="form-section"><h3>${esc(p.alias)}</h3><dl class="kv">${allScopes
              .map((scope) => {
                const a = p.actions[scope];
                return `<dt>${esc(scopeNames[scope])}</dt><dd><strong>${a.allowed ? "Hub 允许" : "拒绝"}</strong> · ${esc(a.reason?.message || a.reason?.code || a.status)}</dd>`;
              })
              .join("")}</dl></section>`,
        )
        .join("") || empty("当前空间没有可显示的项目权限。")
    }${r.runtime_checks?.message ? notice(esc(r.runtime_checks.message)) : ""}<p class="form-note">校验时间：${esc(timeText(r.checked_at))}。角色或 Profile 变化后请刷新结果。</p></div>`;
  }
  async function preview(id) {
    const login = S.session,
      space = S.space_id,
      page = S.page;
    const dialog = modal(
      "连接实际访问结果",
      '<p role="status">正在读取当前权限…</p>',
      "",
      true,
    );
    const intent = S.modalIntent;
    const current = () =>
      login === S.session &&
      space === S.space_id &&
      page === S.page &&
      dialog.isConnected &&
      intent === S.modalIntent;
    try {
      const r = await api(
        "/api/grants/" + encodeURIComponent(id) + "/access-preview",
      );
      if (!current()) return;
      const body = previewHTML(r);
      const result = modal(
        "连接实际访问结果",
        body,
        '<button class="btn ghost" data-action="close-modal">关闭</button><button class="btn primary" data-refresh-access>刷新结果</button>',
        true,
      );
      $("[data-refresh-access]", result).onclick = () => preview(id);
    } catch (error) {
      if (!current()) return;
      modal("连接实际访问结果", notice(esc(error.message), true), "", true);
    }
  }
  return { html, bind, edit, selectorHTML, bindSelector, preview, previewHTML };
})();
