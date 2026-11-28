/* CRM: destaca linhas com alterações e evita perdê-las sem aviso (CSP: sem inline). */
(function () {
  "use strict";
  var CLASSE = "crm-linha--alterada";

  document.querySelectorAll("[data-crm-linha]").forEach(function (linha) {
    ["input", "change"].forEach(function (evento) {
      linha.addEventListener(evento, function () { linha.classList.add(CLASSE); });
    });
  });

  // O select de tag assume a cor da opção escolhida.
  document.querySelectorAll("select[data-crm-tag]").forEach(function (select) {
    select.addEventListener("change", function () {
      ["vermelho", "amarelo", "verde", "azul", "roxo"].forEach(function (c) {
        select.classList.remove("badge--" + c);
      });
      var cor = select.options[select.selectedIndex].getAttribute("data-cor");
      if (cor) { select.classList.add("badge--" + cor); }
    });
  });

  // Salvar recarrega a página: avisa se OUTRAS linhas ainda não foram salvas.
  document.addEventListener("submit", function (e) {
    var form = e.target;
    var nome = form.getAttribute("data-crm-excluir");
    if (nome !== null && !window.confirm("Excluir “" + nome + "” do CRM?")) {
      e.preventDefault();
      return;
    }
    var pergunta = form.getAttribute("data-crm-confirmar");
    if (pergunta && !window.confirm(pergunta)) {
      e.preventDefault();
      return;
    }
    var botao = form.querySelector("button[type=submit]");
    var atual = botao && botao.closest("[data-crm-linha]");
    var outras = Array.prototype.filter.call(
      document.querySelectorAll("tr." + CLASSE),
      function (l) { return l !== atual; }
    );
    if (outras.length && !window.confirm("Há alterações não salvas em outras linhas. Continuar e descartá-las?")) {
      e.preventDefault();
    }
  });
})();
