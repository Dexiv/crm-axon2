import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { Workplace } from "./Workplace";
import "../styles.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Workplace />
  </StrictMode>,
);
