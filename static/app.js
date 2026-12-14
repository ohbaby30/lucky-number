(() => {
  "use strict";

  const body = document.body;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const state = {
    lottery: body.dataset.lottery || "kl8",
    count: Number(body.dataset.count || 11),
    hasGenerated: false,
  };

  const pad = (value) => String(value).padStart(2, "0");

  async function parseJsonSafe(response) {
    const text = await response.text();
    if (!text) return {};
    try {
      return JSON.parse(text);
    } catch {
      return {};
    }
  }

  function ball(value, color) {
    const node = document.createElement("span");
    node.className = `number-ball ball-${color}`;
    node.textContent = pad(value);
    return node;
  }

  function group(label, values, color) {
    const wrapper = document.createElement("div");
    wrapper.className = "selection-group";
    const heading = document.createElement("span");
    heading.className = "group-label";
    heading.textContent = label;
    wrapper.append(heading);
    values.forEach((value, index) => {
      const item = ball(value, color);
      item.style.animationDelay = `${Math.min(index * 45, 500)}ms`;
      wrapper.append(item);
    });
    return wrapper;
  }

  function renderSelection(selection) {
    const stage = document.querySelector("#selection-stage");
    if (!stage || !selection) return;
    stage.replaceChildren();
    if (Array.isArray(selection.numbers)) stage.append(group("本组号码", selection.numbers, "kl8"));
    if (Array.isArray(selection.red)) {
      stage.append(group("红球", selection.red, "red"));
      stage.append(group("蓝球", selection.blue || [], "blue"));
    }
    if (Array.isArray(selection.front)) {
      stage.append(group("前区", selection.front, "front"));
      stage.append(group("后区", selection.back || [], "back"));
    }
  }

  function updateQuery(values) {
    const url = new URL(window.location.href);
    Object.entries(values).forEach(([key, value]) => url.searchParams.set(key, value));
    window.history.replaceState({}, "", url.toString());
  }

  function syncHomeCount(countValue) {
    const countDisplay = document.querySelector("#count-display");
    if (countDisplay) countDisplay.textContent = String(countValue);
    document.querySelectorAll("[data-home-link]").forEach((link) => {
      const url = new URL(link.getAttribute("href") || "/", window.location.origin);
      if (url.searchParams.get("lottery") === "kl8" || state.lottery === "kl8") {
        url.searchParams.set("lottery", "kl8");
        url.searchParams.set("count", String(countValue));
        link.setAttribute("href", `${url.pathname}${url.search}`);
      }
    });
  }

  async function submitRecommendation(event) {
    event.preventDefault();
    const button = document.querySelector("#recommendation-button");
    const error = document.querySelector("#recommendation-error");
    const status = document.querySelector("#recommendation-status");
    if (!button || button.disabled) return;
    const count = document.querySelector("#count-select");
    if (count) count.disabled = true;
    button.disabled = true;
    button.textContent = "正在随机…";
    if (error) error.textContent = "";
    const payload = { lottery: state.lottery };
    if (state.lottery === "kl8") payload.count = state.count;
    try {
      const response = await fetch("/api/recommendation", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify(payload),
      });
      const data = await parseJsonSafe(response);
      if (response.status === 403) throw new Error("登录状态已变化，请刷新页面后重试。");
      if (!response.ok) throw new Error(data.detail || `生成失败（HTTP ${response.status}）`);
      renderSelection(data.selection);
      state.hasGenerated = true;
      if (status) status.textContent = data.saved
        ? "本组号码已保存到选号记录，最多保留10天。"
        : "游客无法查看历史。系统保留号码和来源 IP 最多10天，供管理员审计。";
      updateQuery({ lottery: data.lottery, ...(data.selection.numbers ? { count: data.selection.numbers.length } : {}) });
    } catch (failure) {
      if (error) error.textContent = failure.message || "网络暂时不可用";
    } finally {
      if (count) count.disabled = false;
      button.disabled = false;
      button.textContent = state.hasGenerated ? "再猜一组" : "随机猜一组";
    }
  }

  function initHome() {
    document.querySelector("#recommendation-form")?.addEventListener("submit", submitRecommendation);
    const count = document.querySelector("#count-select");
    const button = document.querySelector("#recommendation-button");
    const status = document.querySelector("#recommendation-status");
    const stage = document.querySelector("#selection-stage");
    const initialStatus = status.textContent;
    const placeholder = stage.firstElementChild;
    if (count) {
      count.value = String(state.count);
      count.disabled = false;
    }
    button.disabled = false;
    count?.addEventListener("change", () => {
      state.count = Number(count.value);
      state.hasGenerated = false;
      stage.replaceChildren(placeholder);
      status.textContent = initialStatus;
      document.querySelector("#recommendation-error").textContent = "";
      button.textContent = "随机猜一组";
      syncHomeCount(state.count);
      updateQuery({ count: state.count });
    });
  }

  async function deleteRecord(button) {
    const recordId = button.dataset.recordId;
    if (!recordId || !window.confirm("确定删除这条选号记录吗？")) return;
    button.disabled = true;
    const error = document.querySelector("#history-error");
    if (error) error.textContent = "";
    try {
      const response = await fetch("/api/history/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ record_id: recordId }),
      });
      const data = await parseJsonSafe(response);
      if (response.status === 403) throw new Error("登录状态已变化，请刷新页面后重试。");
      if (!response.ok) throw new Error(data.detail || `删除失败（HTTP ${response.status}）`);
      button.closest(".history-card")?.remove();
      const list = document.querySelector("#history-list");
      if (list && !list.querySelector(".history-card")) {
        const pager = document.querySelector(".pager");
        if (pager) {
          const next = pager.querySelector('[rel="next"]');
          if (next) window.location.reload();
          else window.location.assign(pager.querySelector('[rel="prev"]').href);
          return;
        }
        const empty = document.createElement("p");
        empty.className = "empty-state";
        empty.textContent = "最近10天还没有选号记录。";
        list.append(empty);
      }
    } catch (failure) {
      button.disabled = false;
      if (error) error.textContent = failure.message || "删除失败";
    }
  }

  function initHistory() {
    document.querySelectorAll(".delete-record").forEach((button) => {
      button.addEventListener("click", () => deleteRecord(button));
    });
  }

  if (document.querySelector("#recommendation-form")) initHome();
  if (document.querySelector("#history-list")) initHistory();
})();
