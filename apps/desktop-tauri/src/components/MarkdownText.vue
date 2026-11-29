<script setup>
import { computed, nextTick, onMounted, ref, watch } from "vue";
import DOMPurify from "dompurify";
import { marked } from "marked";

const props = defineProps({
  text: { type: String, default: "" },
  reveal: { type: Boolean, default: false },
});

const root = ref(null);

// 模型输出直接进 webview，必须清洗；只放行正文需要的标签
const html = computed(() =>
  DOMPurify.sanitize(marked.parse(String(props.text ?? ""), { async: false, breaks: true }), {
    ALLOWED_TAGS: ["p", "strong", "em", "ul", "ol", "li", "br", "code"],
    ALLOWED_ATTR: [],
  })
);

// 每个字包一层，CSS 才能按顺序晕开；块级结构保持不动
function inkify() {
  const el = root.value;
  if (!el) return;
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  const nodes = [];
  let total = 0;
  while (walker.nextNode()) {
    nodes.push(walker.currentNode);
    total += [...walker.currentNode.nodeValue].filter((ch) => ch.trim()).length;
  }
  const step = Math.min(32, 2400 / Math.max(total, 1));
  let index = 0;
  for (const node of nodes) {
    if (!node.nodeValue.trim()) continue;
    const fragment = document.createDocumentFragment();
    for (const ch of node.nodeValue) {
      const span = document.createElement("span");
      span.className = "ink-char";
      span.style.setProperty("--ink-at", `${Math.round(index * step)}ms`);
      span.textContent = ch;
      if (ch.trim()) index += 1;
      fragment.appendChild(span);
    }
    node.replaceWith(fragment);
  }
}

onMounted(() => {
  if (props.reveal) inkify();
});

watch(html, async () => {
  if (!props.reveal) return;
  await nextTick();
  inkify();
});
</script>

<template>
  <div ref="root" class="markdown" :class="{ reveal }" v-html="html"></div>
</template>

<style scoped>
.markdown {
  font-size: 0.875rem;
  line-height: 1.75;
}

.markdown :deep(p) {
  margin: 0 0 0.5rem;
}

.markdown :deep(p:last-child) {
  margin-bottom: 0;
}

.markdown :deep(ul),
.markdown :deep(ol) {
  margin: 0.25rem 0 0.5rem;
  padding-left: 1.15rem;
}

.markdown :deep(:last-child) {
  margin-bottom: 0;
}

.markdown.reveal :deep(.ink-char) {
  animation: ink-bleed 620ms cubic-bezier(0.22, 0.61, 0.36, 1) both;
  animation-delay: calc(60ms + var(--ink-at, 0ms));
}

@keyframes ink-bleed {
  0% {
    opacity: 0;
    filter: blur(0.35em);
    text-shadow: 0 0 0.35em currentColor;
  }

  55% {
    opacity: 0.78;
    filter: blur(0.08em);
  }

  100% {
    opacity: 1;
    filter: blur(0);
    text-shadow: 0 0 0 transparent;
  }
}

@media (prefers-reduced-motion: reduce) {
  .markdown.reveal :deep(.ink-char) {
    animation: none;
  }
}
</style>
