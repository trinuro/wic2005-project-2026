"""Swagger UI page for api.py that shows who is signed in and what they may do.

It is the normal Swagger UI plus a small plugin:

- Before signing in, every endpoint shows the role it needs.
- After "Authorize", the page calls GET /auth/whoami with the token and shows a
  banner with the account, its role, and which endpoints it can and cannot use.
  Each endpoint is then marked as allowed or locked for that role.
- "Logout" clears the banner and the marks.

The token stays in the page's memory only, exactly as in the stock Swagger UI.
"""

from __future__ import annotations

import json

from fastapi.responses import HTMLResponse

SWAGGER_JS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"
SWAGGER_CSS = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css"

_STYLE = """
#teras-auth {
  font-family: sans-serif; margin: 16px auto; max-width: 1420px; padding: 12px 20px;
  border-radius: 6px; border: 1px solid #ccc; background: #f7f7f7; color: #3b4151;
}
#teras-auth.signed-in.admin { border-color: #49cc90; background: #effaf5; }
#teras-auth.signed-in.read { border-color: #61affe; background: #eff7ff; }
#teras-auth.rejected { border-color: #f93e3e; background: #feebeb; }
#teras-auth h3 { margin: 0 0 6px; font-size: 16px; }
#teras-auth .role { display: inline-block; padding: 1px 8px; border-radius: 10px;
  color: #fff; font-size: 12px; margin-left: 6px; vertical-align: middle; }
#teras-auth .role.admin { background: #49cc90; }
#teras-auth .role.read { background: #61affe; }
#teras-auth .columns { display: flex; gap: 32px; flex-wrap: wrap; }
#teras-auth ul { margin: 4px 0 0; padding-left: 18px; font-size: 13px; }
#teras-auth code { font-weight: bold; }
.teras-badge { margin-left: 10px; padding: 2px 8px; border-radius: 10px; font-size: 11px;
  font-family: sans-serif; font-weight: bold; white-space: nowrap; color: #fff; background: #888; }
.teras-badge.public { background: #999; }
.teras-badge.ok { background: #49cc90; }
.teras-badge.locked { background: #f93e3e; }
.opblock.teras-locked { opacity: 0.55; }
"""

_SCRIPT = """
(function () {
  const REQUIRED = {};   // "GET /plans/{plan_id}" -> ["admin", "read"]
  let current = null;    // whoami response while signed in

  const key = (method, path) => method.toUpperCase() + " " + path;
  const label = (roles) => !roles || roles.length === 0 ? "No token needed"
    : roles.length === 1 && roles[0] === "admin" ? "Admin only" : "Admin or reader";
  const escape = (text) => String(text).replace(/[&<>"']/g,
    (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

  function banner(html, cls) {
    let box = document.getElementById("teras-auth");
    if (!box) {
      box = document.createElement("div");
      box.id = "teras-auth";
      const root = document.getElementById("swagger-ui");
      root.parentNode.insertBefore(box, root);
    }
    box.className = cls;
    box.innerHTML = html;
  }

  function signedOut() {
    current = null;
    banner("<h3>Not signed in</h3>Click <b>Authorize</b> and paste the admin or reader API " +
      "token to see your role. Only <code>GET /health</code> works without a token.", "");
    markEndpoints();
  }

  function list(items) {
    if (!items.length) return "<ul><li><i>none</i></li></ul>";
    return "<ul>" + items.map((e) => "<li><code>" + e.method + " " + escape(e.path) +
      "</code> - " + escape(e.summary) + "</li>").join("") + "</ul>";
  }

  async function checkToken(token) {
    banner("<h3>Checking token...</h3>", "");
    let response;
    try {
      response = await fetch("/auth/whoami", {headers: {Authorization: "Bearer " + token}});
    } catch (error) {
      banner("<h3>Cannot reach the API</h3>" + escape(error), "rejected");
      return;
    }
    if (!response.ok) {
      current = null;
      banner("<h3>Token rejected (" + response.status + ")</h3>This token is not valid. " +
        "Click <b>Authorize</b>, then <b>Logout</b>, and paste the correct token.", "rejected");
      markEndpoints();
      return;
    }
    current = await response.json();
    const you = current.role === "admin" ? "You can view <b>and change</b> the network."
      : "You can <b>only view</b> the network. Changes need the admin token.";
    banner("<h3>Signed in as " + escape(current.account) + "<span class='role " +
      escape(current.role) + "'>role: " + escape(current.role) + "</span></h3>" + you +
      "<div class='columns'><div><b>&#10003; You can (" + current.allowed.length + ")</b>" +
      list(current.allowed) + "</div><div><b>&#128274; Not allowed for your role (" +
      current.denied.length + ")</b>" + list(current.denied) + "</div></div>",
      "signed-in " + escape(current.role));
    markEndpoints();
  }

  function markEndpoints() {
    document.querySelectorAll(".opblock").forEach((block) => {
      const method = block.querySelector(".opblock-summary-method");
      const pathNode = block.querySelector(".opblock-summary-path");
      const summary = block.querySelector(".opblock-summary");
      if (!method || !pathNode || !summary) return;
      const path = pathNode.getAttribute("data-path") || pathNode.textContent.trim();
      const roles = REQUIRED[key(method.textContent.trim(), path)];
      if (roles === undefined) return;

      let text, cls;
      if (roles.length === 0) {
        text = "No token needed"; cls = "public";
      } else if (!current) {
        text = label(roles); cls = "";
      } else if (roles.includes(current.role)) {
        text = "\\u2713 You can use this"; cls = "ok";
      } else {
        text = "\\uD83D\\uDD12 " + label(roles); cls = "locked";
      }
      let badge = summary.querySelector(".teras-badge");
      if (!badge) {
        badge = document.createElement("span");
        const anchor = summary.querySelector(".opblock-summary-description");
        (anchor ? anchor.parentNode : summary).insertBefore(badge, anchor ? anchor.nextSibling : null);
      }
      const className = "teras-badge " + cls;
      if (badge.textContent !== text) badge.textContent = text;
      if (badge.className !== className) badge.className = className;
      block.classList.toggle("teras-locked", cls === "locked");
    });
  }

  window.TerasWhoAmIPlugin = function () {
    return {
      statePlugins: {
        auth: {
          wrapActions: {
            authorize: (original) => (payload) => {
              const result = original(payload);
              const scheme = payload && Object.values(payload)[0];
              if (scheme && scheme.value) checkToken(scheme.value);
              return result;
            },
            logout: (original) => (names) => {
              const result = original(names);
              signedOut();
              return result;
            },
          },
        },
      },
    };
  };

  window.TerasLoadRoles = async function (openapiUrl) {
    const spec = await (await fetch(openapiUrl)).json();
    for (const [path, methods] of Object.entries(spec.paths)) {
      for (const [method, operation] of Object.entries(methods)) {
        REQUIRED[key(method, path)] = operation["x-required-roles"] || [];
      }
    }
    signedOut();
    // Swagger re-renders when sections open and close; keep the badges in place.
    new MutationObserver(markEndpoints).observe(
      document.getElementById("swagger-ui"), {childList: true, subtree: true});
  };
})();
"""


def swagger_page(openapi_url: str, title: str) -> HTMLResponse:
    """Return the Swagger UI page with the sign-in banner and role badges."""
    url = json.dumps(openapi_url)
    return HTMLResponse(
        f"""<!DOCTYPE html>
<html>
<head>
<link type="text/css" rel="stylesheet" href="{SWAGGER_CSS}">
<title>{title} - Swagger UI</title>
<style>{_STYLE}</style>
</head>
<body>
<div id="swagger-ui"></div>
<script src="{SWAGGER_JS}"></script>
<script>{_SCRIPT}</script>
<script>
window.ui = SwaggerUIBundle({{
  url: {url},
  dom_id: "#swagger-ui",
  layout: "BaseLayout",
  deepLinking: true,
  showExtensions: false,
  presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
  plugins: [window.TerasWhoAmIPlugin],
}});
window.TerasLoadRoles({url});
</script>
</body>
</html>"""
    )
