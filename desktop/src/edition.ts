export const CORE = import.meta.env.VITE_XULOOM_EDITION === "core" || window.xuloom?.edition === "core";
export const PRODUCT_NAME = CORE ? "Xuloom Core" : "Xuloom";
