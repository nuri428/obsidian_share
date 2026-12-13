(function () {
  var input = document.getElementById("search-input");
  var list = document.getElementById("search-results");
  if (!input || !list) return;
  var timer = null, seq = 0;

  function clear() { list.replaceChildren(); list.hidden = true; }

  function notice(text) {
    list.replaceChildren();
    var li = document.createElement("li");
    li.className = "muted small";
    li.style.padding = ".4rem .5rem";
    li.textContent = text;
    list.appendChild(li);
    list.hidden = false;
  }

  function render(results) {
    list.replaceChildren();
    results.forEach(function (hit) {
      var li = document.createElement("li");
      var a = document.createElement("a");
      a.href = hit.url;                       // server-built, URL-encoded
      a.textContent = hit.title;              // never innerHTML: titles/snippets are user content
      var snippet = document.createElement("span");
      snippet.className = "snippet";
      snippet.textContent = hit.snippet;
      a.appendChild(snippet);
      li.appendChild(a);
      list.appendChild(li);
    });
    if (!results.length) {
      var empty = document.createElement("li");
      empty.className = "muted small";
      empty.style.padding = ".4rem .5rem";
      empty.textContent = "결과 없음";
      list.appendChild(empty);
    }
    list.hidden = false;
  }

  input.addEventListener("input", function () {
    clearTimeout(timer);
    var q = input.value.trim();
    if (!q) { clear(); return; }
    timer = setTimeout(function () {
      var mine = ++seq;
      fetch(input.dataset.endpoint + "?q=" + encodeURIComponent(q) + "&limit=10")
        .then(function (r) {
          if (r.status === 429) { if (mine === seq) notice("검색 요청이 너무 많습니다. 잠시 뒤에 다시 시도하세요."); return null; }
          if (!r.ok) { if (mine === seq) notice("검색할 수 없습니다. 잠시 뒤에 다시 시도하세요."); return null; }
          return r.json();
        })
        .then(function (data) { if (data && mine === seq) render(data.results); })
        .catch(function () { notice("검색할 수 없습니다. 연결을 확인하세요."); });
    }, 350);
  });
  document.addEventListener("click", function (e) { if (!list.contains(e.target) && e.target !== input) clear(); });
  input.addEventListener("keydown", function (e) { if (e.key === "Escape") { clear(); input.blur(); } });
})();
