/* 操作の処理中と失敗の表示。htmx は既定で 4xx/5xx の応答を画面に出さないので、押した行の中に出す。 */
(() => {
  "use strict";
  const HOST = "li.task, li.ai-item, form.add";
  const CONTROLS = "button, select, input";
  const MAX_MESSAGE_LENGTH = 200;
  const NETWORK_ERROR = "hibi につながりません。通信を確かめて、もう一度押してください";
  const LOGIN_ERROR = "ログインが切れています。画面を開き直してください";
  const SERVER_ERROR = "サーバーのエラーで、できませんでした";

  const hostOf = (event) => event.detail.elt?.closest?.(HOST) ?? null;

  /** 処理中は、二度押しできないように、その行のボタンなどを止める。 */
  function setBusy(host, busy) {
    host.classList.toggle("busy", busy);
    host.setAttribute("aria-busy", String(busy));
    host.querySelectorAll(CONTROLS).forEach((control) => { control.disabled = busy; });
  }

  function clearError(host) {
    host.querySelectorAll(".op-error").forEach((node) => node.remove());
  }

  function showError(event, message) {
    const host = hostOf(event);
    if (!host) return;
    clearError(host);
    const node = document.createElement("div");
    node.className = "op-error";
    node.setAttribute("role", "alert");
    node.textContent = message; // 応答の文は HTML として解釈しない
    host.append(node);
    // 選び直した重要度は保存されていないので、元の値に戻す
    const { elt } = event.detail;
    if (elt.matches("select")) {
      [...elt.options].forEach((option) => { option.selected = option.defaultSelected; });
    }
  }

  /** hibi が返した短い文だけをそのまま出す（ログインの JSON や、中継のエラーのページは決まった文にする）。 */
  function messageOf(xhr) {
    if (xhr.status === 401 || xhr.status === 403) return LOGIN_ERROR;
    const text = (xhr.responseText || "").trim();
    const isHtml = (xhr.getResponseHeader("content-type") || "").startsWith("text/html");
    if (isHtml && text && !text.startsWith("<") && text.length <= MAX_MESSAGE_LENGTH) return `できませんでした：${text}`;
    return `${SERVER_ERROR}（${xhr.status}）`;
  }

  document.addEventListener("htmx:beforeRequest", (event) => {
    const host = hostOf(event);
    if (!host) return;
    clearError(host);
    setBusy(host, true);
  });
  document.addEventListener("htmx:afterRequest", (event) => {
    const host = hostOf(event);
    if (host) setBusy(host, false);
  });
  document.addEventListener("htmx:responseError", (event) => showError(event, messageOf(event.detail.xhr)));
  document.addEventListener("htmx:sendError", (event) => showError(event, NETWORK_ERROR));
})();
