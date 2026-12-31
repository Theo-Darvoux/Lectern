declare module "katex/contrib/auto-render" {
  interface AutoRenderOptions {
    delimiters: { left: string; right: string; display: boolean }[];
    throwOnError?: boolean;
  }
  export default function renderMathInElement(element: HTMLElement, options: AutoRenderOptions): void;
}
