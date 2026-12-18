// Prototype only (SIG-246 option B): fake data, no backend. Served by `vite` at /prototype/pdf-import.html.
import React from "react";
import ReactDOM from "react-dom/client";
import "../../components/SingAllCard.css";
import "../../styles.css";
import "./pdfImport.css";
import PdfImportPrototype from "./PdfImportPrototype";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <PdfImportPrototype />
  </React.StrictMode>
);
