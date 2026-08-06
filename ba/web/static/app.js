/* Progressive enhancement only. Every page works with JS off; this adds the
   lazy-expanding tree and a confirm guard for destructive links. */
(function () {
  "use strict";

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function Tree(host) {
    this.host = host;
    this.api = host.dataset.url;
    this.browse = host.dataset.browse.replace(/\/$/, "");
    this.current = host.dataset.current;
    this.load(host.dataset.root, 2).then(function (root) {
      host.textContent = "";
      host.appendChild(this.list(root.children || []));
    }.bind(this)).catch(function () {
      host.textContent = "Tree unavailable.";
    });
  }

  Tree.prototype.load = function (id, depth) {
    var url = this.api + "?item_id=" + encodeURIComponent(id) + "&depth=" + depth;
    return fetch(url, { headers: { Accept: "application/json" } }).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.json();
    });
  };

  Tree.prototype.list = function (nodes) {
    var ul = el("ul");
    nodes.forEach(function (node) {
      if (!node.is_dir) return;
      ul.appendChild(this.item(node));
    }, this);
    return ul;
  };

  Tree.prototype.item = function (node) {
    var li = el("li");
    var row = el("div", "tree-row");
    var toggle = el("button", "tree-toggle", "+");
    toggle.type = "button";
    toggle.setAttribute("aria-expanded", "false");

    var link = el("a", String(node.id) === this.current ? "is-current" : "", node.name);
    link.href = this.browse + "/" + node.id;

    row.appendChild(toggle);
    row.appendChild(link);
    li.appendChild(row);

    var kids = null;
    toggle.addEventListener("click", function () {
      if (kids) {
        var open = kids.hidden;
        kids.hidden = !open;
        toggle.textContent = open ? "−" : "+";
        toggle.setAttribute("aria-expanded", String(open));
        return;
      }
      toggle.textContent = "…";
      this.load(node.id, 1).then(function (full) {
        kids = this.list(full.children || []);
        li.appendChild(kids);
        toggle.textContent = "−";
        toggle.setAttribute("aria-expanded", "true");
      }.bind(this)).catch(function () {
        toggle.textContent = "!";
      });
    }.bind(this));

    return li;
  };

  function guardDestructive() {
    document.addEventListener("click", function (event) {
      var target = event.target.closest("[data-confirm]");
      if (target && !window.confirm(target.dataset.confirm)) event.preventDefault();
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var host = document.querySelector("[data-tree]");
    if (host && window.fetch) new Tree(host);
    guardDestructive();
  });
})();
