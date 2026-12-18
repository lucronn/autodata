// Keep the offsets in their original text nodes, including inside lists and tables.
function tokens(root) {
  const words = [];
  const walker = root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let remaining = 250_000;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (node.parentElement?.closest(".figure-label")) continue;
    remaining -= node.length;
    if (remaining < 0) return null;
    // Compare a decimal as one value. Unit spacing such as 12mm vs 12 mm is immaterial.
    for (const match of node.data.matchAll(/\d+(?:[.,]\d+)*|[\p{L}\p{M}]+|\S/gu)) {
      if (words.length >= 20_000) return null;
      words.push({ node, start: match.index, text: match[0], same: false });
    }
  }
  return words;
}

// Replace each changed text node once, even when many alternate words differ.
function markChanges(words, first) {
  let i = first;
  while (i < words.length) {
    const { node } = words[i];
    const output = node.ownerDocument.createDocumentFragment();
    let offset = 0;
    while (i < words.length && words[i].node === node) {
      const word = words[i++];
      if (word.same) continue;
      while (i < words.length && words[i].node === node && !words[i].same) i++;
      const last = words[i - 1];
      if (word.start > offset) output.append(node.data.slice(offset, word.start));
      offset = last.start + last.text.length;
      const mark = node.ownerDocument.createElement("mark");
      mark.textContent = node.data.slice(word.start, offset);
      output.append(mark);
    }
    if (!offset) continue;
    if (offset < node.length) output.append(node.data.slice(offset));
    node.replaceWith(output);
  }
}

export function highlightChanges(original, workshop) {
  const left = tokens(original);
  const right = tokens(workshop);
  if (!left || !right) return false;

  let first = 0;
  while (first < left.length && first < right.length && left[first].text === right[first].text) first++;
  while (left.length > first && right.length > first && left.at(-1).text === right.at(-1).text) {
    left.pop();
    right.pop();
  }

  // Bound the longest common subsequence table to 16 MB before changing either pane.
  const height = left.length - first + 1;
  const width = right.length - first + 1;
  if (height * width > 8_000_000) return false;
  const lengths = new Uint16Array(height * width);
  for (let row = 1; row < height; row++) {
    const word = left[first + row - 1].text;
    for (let col = 1; col < width; col++) {
      const index = row * width + col;
      lengths[index] = word === right[first + col - 1].text
        ? lengths[index - width - 1] + 1
        : Math.max(lengths[index - width], lengths[index - 1]);
    }
  }
  let row = height - 1;
  let col = width - 1;
  while (row && col) {
    const before = left[first + row - 1];
    const after = right[first + col - 1];
    const index = row * width + col;
    if (before.text === after.text) {
      before.same = after.same = true;
      row--;
      col--;
    } else if (lengths[index - width] >= lengths[index - 1]) {
      row--;
    } else {
      col--;
    }
  }
  markChanges(left, first);
  markChanges(right, first);
  return true;
}
