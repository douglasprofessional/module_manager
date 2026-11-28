/* Editor visual do blog: mantém o textarea #id_content sincronizado. Sem dependências (CSP). */
(function () {
  "use strict";
  var campo = document.getElementById("id_content");
  if (!campo) return;

  var barra = document.createElement("div");
  barra.className = "rte__barra";
  barra.setAttribute("role", "toolbar");
  barra.setAttribute("aria-label", "Formatação");

  var area = document.createElement("div");
  area.className = "rte__area";
  area.contentEditable = "true";
  area.setAttribute("role", "textbox");
  area.setAttribute("aria-multiline", "true");
  area.setAttribute("aria-label", "Conteúdo");
  // DOMParser não executa scripts nem carrega recursos enquanto o HTML é limpo.
  function carregar(html) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    doc.querySelectorAll("script,style,iframe,object,embed").forEach(function (n) { n.remove(); });
    doc.body.querySelectorAll("*").forEach(function (n) {
      Array.prototype.slice.call(n.attributes).forEach(function (a) {
        if (/^on/i.test(a.name) || /^\s*javascript:/i.test(a.value)) n.removeAttribute(a.name);
      });
    });
    area.innerHTML = doc.body.innerHTML;
  }

  var modoHtml = false;
  function sincronizar() {
    if (!modoHtml) campo.value = area.innerHTML === "<br>" ? "" : area.innerHTML;
    campo.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function botao(rotulo, titulo, acao) {
    var b = document.createElement("button");
    b.type = "button";
    b.className = "botao botao--suave botao--pequeno";
    b.textContent = rotulo;
    b.title = titulo;
    b.addEventListener("click", function () {
      if (acao === "html") return alternar(b);
      if (modoHtml) return;
      area.focus();
      acao();
      sincronizar();
    });
    barra.appendChild(b);
  }
  function cmd(nome, valor) { return function () { document.execCommand(nome, false, valor); }; }
  function comUrl(nome, pergunta) {
    return function () {
      var url = window.prompt(pergunta, "https://");
      if (url && /^(https?:\/\/|\/|mailto:)/i.test(url)) document.execCommand(nome, false, url);
    };
  }

  function alternar(b) {
    modoHtml = !modoHtml;
    if (!modoHtml) carregar(campo.value);
    campo.hidden = !modoHtml;
    area.hidden = modoHtml;
    b.setAttribute("aria-pressed", String(modoHtml));
  }

  botao("Parágrafo", "Parágrafo", cmd("formatBlock", "p"));
  botao("H2", "Título", cmd("formatBlock", "h2"));
  botao("H3", "Subtítulo", cmd("formatBlock", "h3"));
  botao("N", "Negrito", cmd("bold"));
  botao("I", "Itálico", cmd("italic"));
  botao("• Lista", "Lista", cmd("insertUnorderedList"));
  botao("1. Lista", "Lista numerada", cmd("insertOrderedList"));
  botao("Link", "Inserir link", comUrl("createLink", "Endereço do link:"));
  botao("Imagem", "Inserir imagem", function () {
    comUrl("insertImage", "Endereço da imagem:")();
    area.querySelectorAll("img:not([alt])").forEach(function (img) {
      img.alt = window.prompt("Texto alternativo da imagem:", "") || "";
    });
  });
  botao("HTML", "Ver código-fonte", "html");

  carregar(campo.value);
  campo.parentNode.insertBefore(barra, campo);
  campo.parentNode.insertBefore(area, campo);
  campo.hidden = true;
  area.addEventListener("input", sincronizar);
})();
