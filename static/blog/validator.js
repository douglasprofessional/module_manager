/* Validação SEO/GEO/A11y ao vivo. Espelha o HTML de templates/blog/_validation.html. */
(function () {
  "use strict";
  var form = document.getElementById("post-form");
  var painel = document.getElementById("validation-panel");
  if (!form || !painel) return;

  var CAMPOS = ["title", "meta_title", "meta_description", "slug", "focus_keyword",
                "excerpt", "content", "featured_image_alt"];
  var DIMS = [["seo", "SEO"], ["geo", "GEO (IA generativa)"], ["accessibility", "Acessibilidade"]];
  var ICONES = { pass: "✓", warn: "!", fail: "✕" };
  var timer = null;
  var pedido = 0;

  // textContent em todo texto vindo do servidor: nada é interpretado como HTML.
  function el(tag, classe, texto) {
    var n = document.createElement(tag);
    if (classe) n.className = classe;
    if (texto !== undefined) n.textContent = texto;
    return n;
  }

  function desenhar(r) {
    painel.textContent = "";
    var bloqueios = r.blocking_issues || [];
    var aviso = el("div", bloqueios.length ? "val-block" : "val-ok",
      bloqueios.length ? "Bloqueios para publicar: " + bloqueios.join(", ")
                       : "Sem bloqueios — pronto para publicar.");
    aviso.setAttribute("role", bloqueios.length ? "alert" : "status");
    painel.appendChild(aviso);

    var notas = el("div", "val-scores");
    [["seo", "SEO"], ["geo", "GEO"], ["accessibility", "A11y"]].forEach(function (d) {
      var caixa = el("div", "val-score val-score--" + r[d[0]].rating);
      caixa.appendChild(el("span", "val-score__num", r[d[0]].score));
      caixa.appendChild(el("span", "val-score__label", d[1]));
      notas.appendChild(caixa);
    });
    painel.appendChild(notas);

    DIMS.forEach(function (d) {
      var g = r[d[0]];
      var det = el("details", "val-group");
      det.open = g.failed > 0;
      var resumo = el("summary", "", d[1]);
      resumo.appendChild(el("span", "val-group__stat", "✓" + g.passed + " !" + g.warnings + " ✕" + g.failed));
      det.appendChild(resumo);
      var lista = el("ul", "check-list");
      g.checks.forEach(function (c) {
        var li = el("li", "check check--" + c.status);
        var icone = el("span", "check__icon", ICONES[c.status] || "•");
        icone.setAttribute("aria-hidden", "true");
        var texto = el("span", "check__text");
        texto.appendChild(el("strong", "", c.label));
        texto.appendChild(el("br"));
        texto.appendChild(el("small", "", c.message));
        li.appendChild(icone);
        li.appendChild(texto);
        lista.appendChild(li);
      });
      det.appendChild(lista);
      painel.appendChild(det);
    });
  }

  function validar() {
    var dados = new FormData();
    CAMPOS.forEach(function (nome) {
      var campo = form.elements[nome];
      dados.append(nome, campo ? campo.value : "");
    });
    var imagem = form.elements.featured_image;
    var temImagem = form.dataset.hasImage === "1" || (imagem && imagem.files && imagem.files.length > 0);
    dados.append("has_featured_image", temImagem ? "1" : "0");

    var meu = ++pedido;
    fetch(form.dataset.validateUrl, {
      method: "POST",
      body: dados,
      credentials: "same-origin",
      headers: {
        "X-CSRFToken": form.elements.csrfmiddlewaretoken.value,
        "X-Requested-With": "XMLHttpRequest"
      }
    }).then(function (resp) {
      if (!resp.ok || resp.redirected) throw new Error(resp.status);
      return resp.json();
    }).then(function (r) {
      if (meu === pedido) desenhar(r);
    }).catch(function () {
      if (meu === pedido) painel.textContent = "Não foi possível validar agora. Recarregue a página e tente de novo.";
    });
  }

  function agendar() {
    clearTimeout(timer);
    timer = setTimeout(validar, 900);
  }

  document.getElementById("btn-validate").addEventListener("click", validar);
  form.addEventListener("input", agendar);
  form.addEventListener("change", agendar);
})();
