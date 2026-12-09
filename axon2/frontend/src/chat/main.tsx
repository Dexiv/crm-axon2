import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { ChatWidget } from "./ChatWidget";
import "../styles.css";

// Ключ виджета берётся из разметки страницы, на которую чат встроен. Он
// публичный и секретом не является: он лишь говорит, к какой организации
// относится чат. Секрет — токен сессии, и он живёт в cookie, недоступной коду.
const корень = document.getElementById("root");

// На рабочем сайте ключ подставляет страница, в которую встроен чат, — это
// атрибут разметки. На учебном стенде встраивать некуда, поэтому допускается
// и адресная строка: `chat.html?key=…`. Секретом ключ не является (ADR-0013),
// поэтому его появление в адресе ничего не раскрывает.
const изРазметки = корень?.dataset["widgetKey"] ?? "";
const изАдреса = new URLSearchParams(window.location.search).get("key") ?? "";
const ключ = изРазметки !== "" ? изРазметки : изАдреса;

createRoot(корень!).render(
  <StrictMode>
    <ChatWidget widgetKey={ключ} />
  </StrictMode>,
);
