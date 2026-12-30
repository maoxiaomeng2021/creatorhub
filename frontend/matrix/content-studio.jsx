import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Icon } from "../ui/primitives";
import { matrixApi, matrixToast } from "./constants";

const STATUS_LABEL = {
  draft: "草稿",
  in_progress: "进行中",
  pending_review: "待审核",
  locked: "已锁定",
  published: "已发布",
  archived: "已归档",
};

const QUALITY_LABEL = {
  not_run: "未运行",
  ok: "通过",
  warn: "需优化",
  blocked: "阻断",
};

const CONNECTOR_KEY_LABEL = {
  accounts: "账号矩阵",
  risk: "风控",
  queue: "发布队列",
  publish: "矩阵群发",
  handoff: "人工交接",
};

const MODE_LABEL = {
  creatorhub_auto_publish: "带入 CreatorHub 矩阵群发",
  creatorhub_draft: "存入 CreatorHub 草稿箱",
  manual_handoff: "生成人工发布包",
};

function splitLines(text) {
  return String(text || "")
    .split(/\r?\n/)
    .map(item => item.trim())
    .filter(Boolean);
}

function splitTags(text) {
  return String(text || "")
    .split(/[,，]/)
    .map(item => item.trim())
    .filter(Boolean);
}

function shortHash(value) {
  return value ? String(value).slice(0, 12) : "—";
}

function formatTime(value) {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString("zh-CN", { hour12: false });
}

function platformName(detail, pid) {
  const card = (detail?.platform_cards || []).find(item => item.platform === pid);
  return card?.spec?.name || pid;
}

function platformForm(detail, pid, contentType) {
  const card = (detail?.platform_cards || []).find(item => item.platform === pid);
  const forms = card?.spec?.content_forms || {};
  return forms[contentType] || Object.values(forms)[0] || null;
}

function newIdempotencyKey() {
  const rand = Math.random().toString(36).slice(2, 12);
  return ("cs-" + Date.now().toString(36) + "-" + rand).slice(0, 64);
}

function riskLabel(state) {
  if (state === "normal") return "正常";
  if (state === "risk") return "风控中";
  if (state === "paused") return "写暂停";
  if (state === "invalid") return "登录失效";
  return state || "未知";
}

function StatusPill({ status }) {
  return <span className={"cs-status cs-status-" + (status || "draft")}>{STATUS_LABEL[status] || status || "草稿"}</span>;
}

function ConnectorPill({ status }) {
  const connected = Boolean(status?.connected);
  return (
    <span className={"cs-connector-pill " + (connected ? "is-connected" : "is-offline")}>
      <i />
      {connected ? "CreatorHub 已连接" : "Connector 未连接"}
    </span>
  );
}

export function ContentStudio({ ctx }) {
  const [meta, setMeta] = useState(null);
  const [overview, setOverview] = useState(null);
  const [selectedId, setSelectedId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [showNew, setShowNew] = useState(false);
  const [newProject, setNewProject] = useState({ title: "", goal: "", audience: "", platforms: ["xhs", "wechat_oa", "zhihu", "toutiao"] });
  const [briefForm, setBriefForm] = useState(null);
  const [draftForm, setDraftForm] = useState(null);
  const [variantForms, setVariantForms] = useState({});
  const [activePlatform, setActivePlatform] = useState("xhs");
  const [selectedAccounts, setSelectedAccounts] = useState([]);
  const [deliveryMode, setDeliveryMode] = useState("");
  const [pushResult, setPushResult] = useState(null);
  const [idempotencyKey, setIdempotencyKey] = useState(newIdempotencyKey);
  const [lastSyncedHash, setLastSyncedHash] = useState("");

  const corePlatforms = meta?.core_platforms || [];
  const platformMap = useMemo(() => Object.fromEntries(corePlatforms.map(spec => [spec.id, spec])), [corePlatforms]);
  const activeSpec = platformMap[activePlatform] || null;
  const activeVariant = detail ? (detail.variants || []).find(v => v.platform === activePlatform) : null;
  const activeForm = activeVariant ? platformForm(detail, activePlatform, activeVariant.content_type) : platformForm(detail, activePlatform, null);
  const activeVariantForm = variantForms[activePlatform] || { title: "", body_markdown: "", tags: "", media: "" };

  const loadMeta = useCallback(async () => {
    try {
      const data = await matrixApi("/api/content-studio/meta");
      setMeta(data);
    } catch (e) {
      setError(e.message || "读取图文工作台元数据失败");
    }
  }, []);

  const loadOverview = useCallback(async (preferredId) => {
    try {
      const data = await matrixApi("/api/content-studio/overview");
      setOverview(data);
      const items = data.projects || [];
      const target = preferredId || selectedId || items[0]?.id || null;
      if (target && items.some(item => item.id === target)) {
        setSelectedId(target);
      } else if (items[0]?.id) {
        setSelectedId(items[0].id);
      }
    } catch (e) {
      setError(e.message || "读取内容项目总览失败");
    }
  }, [selectedId]);

  const syncDetailToForms = useCallback((data) => {
    if (!data) return;
    const b = data.brief || {};
    setBriefForm({
      target_audience: b.target_audience || "",
      article_goal: b.article_goal || "",
      core_argument: b.core_argument || "",
      content_pillars: (b.content_pillars || []).join("\n"),
      key_points: (b.key_points || []).join("\n"),
      cta: b.cta || "",
      tone: b.tone || "",
      constraints: (b.constraints || []).join("\n"),
    });
    const d = data.draft || {};
    setDraftForm({
      title: d.title || "",
      tags: (d.tags || []).join(", "),
      body_markdown: d.body_markdown || "",
      visual_anchor: d.visual_anchor || "",
    });
    const forms = {};
    (data.variants || []).forEach(variant => {
      const media = (variant.media_refs || []).map(item => item.ref || "").filter(Boolean).join("\n");
      forms[variant.platform] = {
        title: variant.title || "",
        body_markdown: variant.body_markdown || "",
        tags: (variant.tags || []).join(", "),
        media,
      };
    });
    setVariantForms(forms);
    const platforms = data.project?.platforms || [];
    if (platforms.length && !platforms.includes(activePlatform)) {
      setActivePlatform((data.variants || [])[0]?.platform || platforms[0]);
    }
    const variants = data.variants || [];
    const current = variants.find(v => v.platform === activePlatform) || variants[0] || null;
    const hash = current?.version_hash || "";
    if (hash !== lastSyncedHash) {
      setIdempotencyKey(newIdempotencyKey());
      setLastSyncedHash(hash);
      setPushResult(null);
    }
  }, [activePlatform, lastSyncedHash]);

  const loadDetail = useCallback(async (projectId) => {
    if (!projectId) {
      setDetail(null);
      return;
    }
    setLoading(true);
    try {
      const data = await matrixApi("/api/content-studio/projects/" + projectId);
      setDetail(data);
      syncDetailToForms(data);
      const accounts = (data.connector?.accounts || []).filter(a => a.platform === activePlatform && a.can_publish && a.risk_state === "normal");
      setSelectedAccounts(accounts.map(a => a.id));
      const spec = (data.platform_cards || []).find(c => c.platform === activePlatform)?.spec;
      setDeliveryMode(spec?.distribution_mode || (activePlatform === "xhs" ? "creatorhub_auto_publish" : "manual_handoff"));
      setError("");
    } catch (e) {
      setError(e.message || "读取项目详情失败");
    } finally {
      setLoading(false);
    }
  }, [activePlatform, syncDetailToForms]);

  const refreshAll = useCallback(async (preferredId) => {
    setBusy("refresh");
    await Promise.all([loadMeta(), loadOverview(preferredId)]);
    if (preferredId || selectedId) await loadDetail(preferredId || selectedId);
    setBusy("");
  }, [loadMeta, loadOverview, loadDetail, selectedId]);

  useEffect(() => { if (ctx?.tab === "content-studio") refreshAll(); }, [ctx?.tab]);
  useEffect(() => {
    const onRefresh = () => { if (ctx?.tab === "content-studio") refreshAll(selectedId); };
    window.addEventListener("creatorhub:content-studio:refresh", onRefresh);
    return () => window.removeEventListener("creatorhub:content-studio:refresh", onRefresh);
  }, [ctx?.tab, refreshAll, selectedId]);
  useEffect(() => {
    if (selectedId) loadDetail(selectedId);
  }, [selectedId, activePlatform, loadDetail]);

  const selectProject = async (projectId) => {
    setSelectedId(projectId);
    setPushResult(null);
    setError("");
  };

  const createProject = async () => {
    if (!newProject.title.trim()) {
      matrixToast("请输入项目标题", "err");
      return;
    }
    setBusy("create");
    try {
      const data = await matrixApi("/api/content-studio/projects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: newProject.title.trim(),
          goal: newProject.goal.trim(),
          audience: newProject.audience.trim(),
          platforms: newProject.platforms,
          format: "article",
        }),
      });
      matrixToast("内容项目已创建", "ok");
      setShowNew(false);
      setNewProject({ title: "", goal: "", audience: "", platforms: ["xhs", "wechat_oa", "zhihu", "toutiao"] });
      await loadOverview(data.project.id);
      setSelectedId(data.project.id);
      await loadDetail(data.project.id);
    } catch (e) {
      matrixToast(e.message || "创建失败", "err");
    } finally {
      setBusy("");
    }
  };

  const saveProject = async () => {
    if (!detail?.project) return;
    setBusy("project");
    try {
      const data = await matrixApi("/api/content-studio/projects/" + detail.project.id, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: detail.project.title,
          description: detail.project.description || "",
          goal: detail.project.goal || "",
          audience: detail.project.audience || "",
          status: detail.project.status,
        }),
      });
      matrixToast("项目信息已保存", "ok");
      await loadDetail(detail.project.id);
      await loadOverview(detail.project.id);
      return data;
    } catch (e) {
      matrixToast(e.message || "保存失败", "err");
    } finally {
      setBusy("");
    }
  };

  const saveBrief = async () => {
    if (!detail?.project || !briefForm) return;
    setBusy("brief");
    try {
      await matrixApi("/api/content-studio/projects/" + detail.project.id + "/brief", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          target_audience: briefForm.target_audience,
          article_goal: briefForm.article_goal,
          core_argument: briefForm.core_argument,
          content_pillars: splitLines(briefForm.content_pillars),
          key_points: splitLines(briefForm.key_points),
          cta: briefForm.cta,
          tone: briefForm.tone,
          constraints: splitLines(briefForm.constraints),
        }),
      });
      matrixToast("Brief 已保存", "ok");
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "保存 Brief 失败", "err");
    } finally {
      setBusy("");
    }
  };

  const saveDraft = async () => {
    if (!detail?.project || !draftForm) return;
    setBusy("draft");
    try {
      await matrixApi("/api/content-studio/projects/" + detail.project.id + "/draft", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: draftForm.title,
          tags: splitTags(draftForm.tags),
          body_markdown: draftForm.body_markdown,
          visual_anchor: draftForm.visual_anchor,
          snapshot: true,
        }),
      });
      matrixToast("母稿已保存并生成版本快照", "ok");
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "保存母稿失败", "err");
    } finally {
      setBusy("");
    }
  };

  const createVariant = async (platform) => {
    if (!detail?.project) return;
    setBusy("variant-create-" + platform);
    try {
      await matrixApi("/api/content-studio/projects/" + detail.project.id + "/variants", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ platform, derive_from_draft: true }),
      });
      setActivePlatform(platform);
      matrixToast("平台版本已创建", "ok");
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "创建平台版本失败", "err");
    } finally {
      setBusy("");
    }
  };

  const saveVariant = async (platform) => {
    if (!detail?.project || !activeVariant) return;
    setBusy("variant-" + platform);
    try {
      const form = variantForms[platform] || activeVariantForm;
      const mediaRefs = splitLines(form.media).map(ref => ({
        ref,
        kind: platform === "xhs" ? "image" : "image",
        ratio: platform === "xhs" ? "3:4" : "",
        caption: "",
      }));
      await matrixApi("/api/content-studio/projects/" + detail.project.id + "/variants/" + activeVariant.id, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: form.title,
          body_markdown: form.body_markdown,
          tags: splitTags(form.tags),
          media_refs: mediaRefs,
        }),
      });
      matrixToast("平台版本已保存并重新计算版本哈希", "ok");
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "保存平台版本失败", "err");
    } finally {
      setBusy("");
    }
  };

  const runQuality = async (platform) => {
    if (!detail?.project) return;
    setBusy("quality-" + platform);
    try {
      const data = await matrixApi("/api/content-studio/projects/" + detail.project.id + "/quality-check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ platform }),
      });
      matrixToast("质量门结果：" + (QUALITY_LABEL[data.overall] || data.overall), data.overall === "ok" ? "ok" : "info");
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "质量门运行失败", "err");
    } finally {
      setBusy("");
    }
  };

  const approveReview = async () => {
    if (!detail?.project) return;
    setBusy("review");
    try {
      const data = await matrixApi("/api/content-studio/projects/" + detail.project.id + "/review/approve", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approved_by: "CreatorHub 本地审核人", note: "TAS-258 图文工作台审核" }),
      });
      matrixToast("审核通过并锁定版本 v" + data.review.version_no, "ok");
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "审核锁定失败", "err");
    } finally {
      setBusy("");
    }
  };

  const toggleAccount = (accountId) => {
    setSelectedAccounts(current => current.includes(accountId) ? current.filter(id => id !== accountId) : [...current, accountId]);
  };

  const pushToCreatorHub = async () => {
    if (!detail?.project) return;
    if (!activeVariant) {
      matrixToast("请先创建并保存当前平台版本", "err");
      return;
    }
    setBusy("push");
    setPushResult(null);
    try {
      const mode = deliveryMode || (activePlatform === "xhs" ? "creatorhub_auto_publish" : "manual_handoff");
      const isManual = mode === "manual_handoff";
      const url = isManual
        ? "/api/content-studio/projects/" + detail.project.id + "/manual-handoff"
        : "/api/content-studio/projects/" + detail.project.id + "/push";
      const payload = isManual
        ? { platform: activePlatform, account_hint: selectedAccounts.length ? "已选账号 " + selectedAccounts.join(", ") : "" }
        : { platform: activePlatform, account_ids: selectedAccounts, delivery_mode: mode };
      const data = await matrixApi(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
        body: JSON.stringify(payload),
      });
      setPushResult(data);
      if (isManual) {
        matrixToast("人工发布包已生成：" + data.receipt_id, "ok");
      } else {
        matrixToast(data.replayed ? "幂等回放：返回原提交结果" : "已带入 CreatorHub 队列：" + data.created_count + " 个任务", "ok");
      }
      await loadDetail(detail.project.id);
    } catch (e) {
      matrixToast(e.message || "分发失败", "err");
      setPushResult({ error: e.message || "分发失败" });
    } finally {
      setBusy("");
    }
  };

  const accounts = detail?.connector?.accounts || [];
  const platformAccounts = accounts.filter(account => account.platform === activePlatform);
  const connectorStatus = detail?.connector?.status || meta?.connector;
  const variantLimits = activeForm || {};
  const currentVariantCheck = activeVariant?.platform_check?.validation || null;
  const reviewCurrent = Boolean(detail?.reviews_current);
  const latestReview = detail?.latest_approved_review || null;
  const projectStatus = detail?.project?.status || "draft";

  return (
    <div className="cs-shell">
      <div className="cs-head">
        <div className="cs-head-copy">
          <div className="cs-title-line">
            <h3>图文内容工作台</h3>
            <span className="cs-tag">方案 B · React island + API 迁入</span>
          </div>
          <p>Brief → 母稿 → 平台版本 → 质量门 → 审核锁定 → CreatorHub 真实矩阵群发 / 人工交接。预检、幂等、队列与风控全部复用 CreatorHub 现有链路。</p>
        </div>
        <div className="cs-head-actions">
          <ConnectorPill status={connectorStatus} />
          <button type="button" className="ghost sm" onClick={() => refreshAll(selectedId)} disabled={busy !== ""}>
            <Icon name="refresh" />刷新
          </button>
          <button type="button" className="sm" onClick={() => setShowNew(v => !v)}>
            <Icon name={showNew ? "x" : "plus"} />{showNew ? "取消" : "新建内容项目"}
          </button>
        </div>
      </div>

      {error ? <div className="cs-alert is-error" role="alert">{error}</div> : null}
      {showNew ? (
        <div className="cs-new-card">
          <div className="cs-new-grid">
            <label className="cs-field"><span>项目标题</span><input value={newProject.title} onChange={e => setNewProject({ ...newProject, title: e.target.value })} placeholder="例：AI 效率工具的 3 个真实用法" /></label>
            <label className="cs-field"><span>内容目标</span><input value={newProject.goal} onChange={e => setNewProject({ ...newProject, goal: e.target.value })} placeholder="希望读者获得什么 / 下一步行动" /></label>
            <label className="cs-field"><span>目标受众</span><input value={newProject.audience} onChange={e => setNewProject({ ...newProject, audience: e.target.value })} placeholder="例：正在搭建个人工作流的创作者" /></label>
          </div>
          <div className="cs-new-platforms">
            <span className="mut">目标平台</span>
            {corePlatforms.map(spec => {
              const checked = newProject.platforms.includes(spec.id);
              return (
                <label key={spec.id} className={"cs-check-chip " + (checked ? "is-on" : "")}>
                  <input type="checkbox" checked={checked} onChange={() => setNewProject({ ...newProject, platforms: checked ? newProject.platforms.filter(id => id !== spec.id) : [...newProject.platforms, spec.id] })} />
                  <span>{spec.name}</span>
                </label>
              );
            })}
            <button type="button" className="sm" onClick={createProject} disabled={busy === "create"}>
              <Icon name="check" />{busy === "create" ? "创建中…" : "创建并进入工作台"}
            </button>
          </div>
        </div>
      ) : null}

      <div className="cs-layout">
        <aside className="cs-sidebar">
          <div className="cs-stats">
            <div><b>{overview?.counts?.total || 0}</b><span>全部项目</span></div>
            <div><b>{overview?.counts?.in_progress || 0}</b><span>进行中</span></div>
            <div><b>{overview?.counts?.locked || 0}</b><span>已锁定</span></div>
            <div><b>{overview?.counts?.published || 0}</b><span>已发布</span></div>
          </div>
          <div className="cs-side-title"><span>内容项目</span><span className="mut">{overview?.projects?.length || 0}</span></div>
          <div className="cs-project-list">
            {(overview?.projects || []).map(project => (
              <button key={project.id} type="button" className={"cs-project-item " + (project.id === selectedId ? "is-active" : "")} onClick={() => selectProject(project.id)}>
                <div className="cs-project-item-head">
                  <b>{project.title}</b>
                  <StatusPill status={project.status} />
                </div>
                <div className="cs-project-item-meta">
                  <span>{(project.platforms || []).map(pid => platformName({ platform_cards: corePlatforms.map(spec => ({ platform: spec.id, spec })) }, pid)).join(" / ")}</span>
                  <span>{project.variant_count || 0} 个平台版本</span>
                </div>
                <div className="cs-progress"><i style={{ width: Math.max(0, Math.min(100, Number(project.completion || 0))) + "%" }} /></div>
              </button>
            ))}
            {!overview?.projects?.length ? <div className="cs-empty small">还没有内容项目，点击右上角「新建内容项目」开始。</div> : null}
          </div>
          <div className="cs-side-title"><span>最近动态</span></div>
          <div className="cs-activity-list">
            {(overview?.activities || []).slice(0, 8).map(item => (
              <div key={item.id} className="cs-activity-item">
                <b>{item.action}</b>
                <span>{item.detail || item.project_title}</span>
                <time>{formatTime(item.created_at)}</time>
              </div>
            ))}
            {!overview?.activities?.length ? <div className="cs-empty small">暂无动态</div> : null}
          </div>
        </aside>

        <main className="cs-main">
          {!detail ? (
            <div className="cs-empty big">{loading ? "正在读取项目…" : "从左侧选择一个内容项目，或新建项目开始图文创作。"}</div>
          ) : (
            <>
              <div className="cs-project-head">
                <div>
                  <div className="cs-breadcrumb"><span>内容项目</span><span>/</span><span>#{detail.project.id}</span><StatusPill status={projectStatus} /></div>
                  <input className="cs-title-input" value={detail.project.title || ""} onChange={e => setDetail({ ...detail, project: { ...detail.project, title: e.target.value } })} />
                  <div className="cs-project-sub">
                    <span>质量门：<b>{QUALITY_LABEL[detail.project.quality_gate] || detail.project.quality_gate}</b></span>
                    <span>完成度：<b>{detail.project.completion || 0}%</b></span>
                    <span>当前哈希：<code>{shortHash(detail.current_version_hash)}</code></span>
                    <span>审核：<b className={reviewCurrent ? "ok" : "warn"}>{reviewCurrent ? "已锁定 v" + latestReview?.version_no : "未锁定 / 已失效"}</b></span>
                  </div>
                </div>
                <div className="cs-project-head-actions">
                  <button type="button" className="ghost sm" onClick={saveProject} disabled={busy === "project"}>保存项目信息</button>
                </div>
              </div>

              <div className="cs-panel-grid">
                <section className="cs-card">
                  <header><h4>01 · 内容 Brief</h4><span className="mut">目标、受众、核心论点与边界</span></header>
                  <div className="cs-form-grid two">
                    <label className="cs-field"><span>目标受众</span><input value={briefForm?.target_audience || ""} onChange={e => setBriefForm({ ...briefForm, target_audience: e.target.value })} /></label>
                    <label className="cs-field"><span>内容目标</span><input value={briefForm?.article_goal || ""} onChange={e => setBriefForm({ ...briefForm, article_goal: e.target.value })} /></label>
                  </div>
                  <label className="cs-field"><span>核心论点</span><textarea rows={2} value={briefForm?.core_argument || ""} onChange={e => setBriefForm({ ...briefForm, core_argument: e.target.value })} /></label>
                  <div className="cs-form-grid two">
                    <label className="cs-field"><span>内容支柱（每行一条）</span><textarea rows={2} value={briefForm?.content_pillars || ""} onChange={e => setBriefForm({ ...briefForm, content_pillars: e.target.value })} /></label>
                    <label className="cs-field"><span>关键点（每行一条）</span><textarea rows={2} value={briefForm?.key_points || ""} onChange={e => setBriefForm({ ...briefForm, key_points: e.target.value })} /></label>
                  </div>
                  <div className="cs-form-grid two">
                    <label className="cs-field"><span>行动号召 CTA</span><input value={briefForm?.cta || ""} onChange={e => setBriefForm({ ...briefForm, cta: e.target.value })} /></label>
                    <label className="cs-field"><span>语气 / 风格</span><input value={briefForm?.tone || ""} onChange={e => setBriefForm({ ...briefForm, tone: e.target.value })} /></label>
                  </div>
                  <div className="cs-card-actions"><button type="button" className="sm" onClick={saveBrief} disabled={busy === "brief"}><Icon name="check" />{busy === "brief" ? "保存中…" : "保存 Brief"}</button></div>
                </section>

                <section className="cs-card">
                  <header><h4>02 · 母稿</h4><span className="mut">v{detail.draft?.current_version_no || 1} · {detail.draft?.body_count || 0} 字</span></header>
                  <div className="cs-form-grid two">
                    <label className="cs-field"><span>母稿标题</span><input value={draftForm?.title || ""} onChange={e => setDraftForm({ ...draftForm, title: e.target.value })} /></label>
                    <label className="cs-field"><span>标签（逗号分隔）</span><input value={draftForm?.tags || ""} onChange={e => setDraftForm({ ...draftForm, tags: e.target.value })} /></label>
                  </div>
                  <label className="cs-field"><span>正文（Markdown）</span><textarea rows={7} value={draftForm?.body_markdown || ""} onChange={e => setDraftForm({ ...draftForm, body_markdown: e.target.value })} placeholder="先写母稿，再派生出各平台版本…" /></label>
                  <div className="cs-card-actions"><button type="button" className="sm" onClick={saveDraft} disabled={busy === "draft"}><Icon name="check" />{busy === "draft" ? "保存中…" : "保存母稿并生成快照"}</button></div>
                </section>
              </div>

              <section className="cs-card">
                <header>
                  <h4>03 · 平台版本</h4>
                  <span className="mut">平台规格来自共享 platform_specs（{meta?.spec_version || "—"}）</span>
                </header>
                <div className="cs-platform-tabs">
                  {(detail.project.platforms || corePlatforms.map(s => s.id)).map(pid => {
                    const has = (detail.variants || []).some(v => v.platform === pid);
                    const spec = platformMap[pid];
                    return (
                      <button key={pid} type="button" className={"cs-platform-tab " + (pid === activePlatform ? "is-active" : "") + (has ? " has-variant" : "")} onClick={() => setActivePlatform(pid)}>
                        <span>{spec?.name || pid}</span>
                        <em>{has ? "已建版本" : "未创建"}</em>
                      </button>
                    );
                  })}
                </div>
                {!activeVariant ? (
                  <div className="cs-empty">
                    <b>{activeSpec?.name || activePlatform} 还没有平台版本</b>
                    <span>{activeSpec?.constraint_summary || "创建后将自动从母稿派生并校验平台约束"}</span>
                    <button type="button" className="sm" onClick={() => createVariant(activePlatform)} disabled={busy === "variant-create-" + activePlatform}>
                      <Icon name="plus" />从母稿创建 {activeSpec?.name || activePlatform} 版本
                    </button>
                  </div>
                ) : (
                  <>
                    <div className="cs-variant-meta">
                      <span>内容形态：<b>{activeVariant.content_type}</b></span>
                      <span>约束：<b>{activeSpec?.constraint_summary || "—"}</b></span>
                      <span>版本哈希：<code>{shortHash(activeVariant.version_hash)}</code></span>
                      <span className={"cs-check cs-check-" + (currentVariantCheck?.status || "unknown")}>校验：<b>{currentVariantCheck?.status === "ok" ? "通过" : currentVariantCheck?.status === "warn" ? "需优化" : currentVariantCheck?.status === "blocked" ? "阻断" : "—"}</b></span>
                    </div>
                    <div className="cs-form-grid two">
                      <label className="cs-field">
                        <span>标题 <em className={variantLimits.title_limit && (activeVariantForm.title || "").length > variantLimits.title_limit ? "over" : ""}>{(activeVariantForm.title || "").length} / {variantLimits.title_limit || "—"}</em></span>
                        <input value={activeVariantForm.title || ""} onChange={e => setVariantForms({ ...variantForms, [activePlatform]: { ...activeVariantForm, title: e.target.value } })} />
                      </label>
                      <label className="cs-field"><span>标签（逗号分隔）</span><input value={activeVariantForm.tags || ""} onChange={e => setVariantForms({ ...variantForms, [activePlatform]: { ...activeVariantForm, tags: e.target.value } })} /></label>
                    </div>
                    <label className="cs-field">
                      <span>正文 <em className={variantLimits.body_limit && (activeVariantForm.body_markdown || "").length > variantLimits.body_limit ? "over" : ""}>{(activeVariantForm.body_markdown || "").length} / {variantLimits.body_limit || "—"}</em></span>
                      <textarea rows={7} value={activeVariantForm.body_markdown || ""} onChange={e => setVariantForms({ ...variantForms, [activePlatform]: { ...activeVariantForm, body_markdown: e.target.value } })} />
                    </label>
                    <label className="cs-field">
                      <span>素材引用（每行一个：本地图片路径或素材库 signed ref{activePlatform === "xhs" ? "；小红书自动发布至少 1 张 3:4 图" : ""}）</span>
                      <textarea rows={2} value={activeVariantForm.media || ""} onChange={e => setVariantForms({ ...variantForms, [activePlatform]: { ...activeVariantForm, media: e.target.value } })} placeholder="/path/to/cover.png 或 upload:xxxx:0:sig" />
                    </label>
                    {currentVariantCheck?.issues?.length ? (
                      <div className="cs-issues">
                        {currentVariantCheck.issues.map((issue, idx) => (
                          <span key={idx} className={"cs-issue " + (issue.level === "blocked" ? "is-blocked" : "is-warn")}>{issue.message}</span>
                        ))}
                      </div>
                    ) : null}
                    <div className="cs-card-actions">
                      <button type="button" className="sm" onClick={() => saveVariant(activePlatform)} disabled={busy === "variant-" + activePlatform}><Icon name="check" />{busy === "variant-" + activePlatform ? "保存中…" : "保存平台版本"}</button>
                      <button type="button" className="ghost sm" onClick={() => runQuality(activePlatform)} disabled={busy === "quality-" + activePlatform}><Icon name="shield" />{busy === "quality-" + activePlatform ? "检查中…" : "运行质量门"}</button>
                    </div>
                  </>
                )}
              </section>

              <section className="cs-card cs-review-card">
                <header>
                  <h4>04 · 审核锁定</h4>
                  <span className="mut">锁定后内容改动会自动使审核失效</span>
                </header>
                <div className="cs-review-row">
                  <div>
                    <b className={reviewCurrent ? "ok" : "warn"}>{reviewCurrent ? "当前版本已通过审核并锁定" : "当前版本未锁定"}</b>
                    <p className="mut">{latestReview ? "最近锁定：v" + latestReview.version_no + " · " + latestReview.approved_by + " · " + formatTime(latestReview.approved_at) + " · " + shortHash(latestReview.version_hash) : "通过审核后，平台版本才允许带入 CreatorHub 群发或生成人工发布包。"}</p>
                  </div>
                  <button type="button" className="sm" onClick={approveReview} disabled={busy === "review" || !(detail.variants || []).length}><Icon name="shield" />{busy === "review" ? "锁定中…" : "通过并锁定当前版本"}</button>
                </div>
              </section>

              <section className="cs-card cs-distribution-card">
                <header>
                  <h4>05 · CreatorHub 分发（真实 Connector）</h4>
                  <span className="mut">{activeSpec?.name || activePlatform} · {MODE_LABEL[deliveryMode] || deliveryMode}</span>
                </header>
                <div className="cs-connector-grid">
                  {(connectorStatus?.entries || []).map(entry => (
                    <div key={entry.key} className="cs-connector-entry">
                      <b>{CONNECTOR_KEY_LABEL[entry.key] || entry.label}</b>
                      <span>{entry.status}</span>
                      <em className={entry.connected ? "ok" : "warn"}>{entry.connected ? "已连接" : "待连接"}</em>
                    </div>
                  ))}
                </div>
                <div className="cs-dist-row">
                  <label className="cs-field cs-mode-field"><span>分发方式</span>
                    <select value={deliveryMode} onChange={e => setDeliveryMode(e.target.value)}>
                      {(activeSpec?.supported_distribution_modes || ["creatorhub_auto_publish", "creatorhub_draft", "manual_handoff"]).map(mode => (
                        <option key={mode} value={mode}>{MODE_LABEL[mode] || mode}</option>
                      ))}
                    </select>
                  </label>
                  <div className="cs-accounts">
                    <span className="mut">发布账号（真实 MatrixGroup / 账号矩阵）</span>
                    {platformAccounts.length ? platformAccounts.map(account => (
                      <label key={account.id} className={"cs-account " + (account.risk_state !== "normal" ? "is-risk " : "")}>
                        <input type="checkbox" checked={selectedAccounts.includes(account.id)} onChange={() => toggleAccount(account.id)} disabled={!account.can_publish || account.risk_state !== "normal"} />
                        <span>{account.display_name}</span>
                        <em>{account.group_name || "未分组"} · {riskLabel(account.risk_state)}</em>
                      </label>
                    )) : <span className="mut">当前平台还没有 CreatorHub 账号；请先在「账号矩阵」添加/登录账号。</span>}
                  </div>
                </div>
                <div className="cs-card-actions">
                  <button type="button" className="sm" onClick={pushToCreatorHub} disabled={busy === "push" || !reviewCurrent}>
                    <Icon name="send" />{busy === "push" ? "提交中…" : deliveryMode === "manual_handoff" ? "生成人工发布包" : "带入 CreatorHub 矩阵群发"}
                  </button>
                  {!reviewCurrent ? <span className="cs-hint">请先「通过并锁定当前版本」再分发。</span> : null}
                  <span className="cs-hint">幂等键：<code>{idempotencyKey}</code></span>
                </div>
                {pushResult ? (
                  <div className={"cs-result " + (pushResult.error ? "is-error" : "")}>
                    {pushResult.error ? <b>{pushResult.error}</b> : (
                      <>
                        <div className="cs-result-head">
                          <b>{pushResult.status === "handoff_ready" ? "人工发布包已生成" : pushResult.status === "draft_created" ? "CreatorHub 草稿已创建" : "已带入 CreatorHub 队列"}</b>
                          {pushResult.replayed ? <span className="cs-tag">幂等回放</span> : null}
                          {pushResult.receipt_id ? <code>{pushResult.receipt_id}</code> : null}
                        </div>
                        {pushResult.tasks ? <div className="cs-result-line">任务：{(pushResult.tasks || []).map(t => "#" + t.id + " " + t.platform + " / " + t.status).join("，") || "—"}</div> : null}
                        {pushResult.risk_warnings?.length ? <div className="cs-result-line warn">风控提示：{pushResult.risk_warnings.map(w => "账号 #" + w.account_id + " " + w.state).join("，")}（执行前仍由 CreatorHub risk.preflight 复核）</div> : null}
                        {pushResult.manifest ? <div className="cs-result-line">平台：{pushResult.manifest.platform_name} · v{pushResult.manifest.version_no} · {pushResult.manifest.title}</div> : null}
                      </>
                    )}
                  </div>
                ) : null}
                {detail.distribution_plans?.length ? (
                  <div className="cs-plans">
                    <span className="mut">分发记录</span>
                    {detail.distribution_plans.map(plan => (
                      <span key={plan.id} className="cs-plan-chip">{plan.platform} · {plan.channel} · {plan.status} · v{plan.version_no}</span>
                    ))}
                  </div>
                ) : null}
              </section>
            </>
          )}
        </main>
      </div>
    </div>
  );
}
