// Pure catalog helpers are shared by the browser and the regression suite.
export function configurationLabel(item) {
  const displacement = typeof item.engine === 'string' && /^\d+(?:\.\d+)?$/.test(item.engine);
  const variant = item.engine_variant === 'ELECTRIC' ? 'Electric' : item.engine_variant;
  const engine = [displacement ? `${item.engine} L` : item.engine, variant].filter(Boolean).join(' ');
  const trim = item.trim === 'SKYACTIVG' ? 'SKYACTIV-G' : item.trim;
  return [engine, trim, item.body_style, item.drivetrain].filter(Boolean).join(' / ') || 'Base configuration';
}

export function selectorLabel(name, item) {
  if (name === 'year') return String(item.year);
  if (name === 'make' && item.id === 'bmw') return 'BMW';
  if (name === 'model' && item.id === 'cruze-gen-ii-vin-b') return 'Cruze (Gen II – VIN B)';
  if (name === 'model' && item.id === 'cruze-vin-p') return 'Cruze (VIN P)';
  if (name === 'model' && typeof item.name === 'string') {
    return item.name.replace(/^cr[- ]v\b/i, 'CR-V').replace(/^cx[- ]5\b/i, 'CX-5')
      .replace(/\bxdrive\b/i, 'xDrive').replace(/^(430i (?:xDrive )?(?:Coupe|Convertible)) (G2[23])$/, '$1 ($2)')
      .replace(/\b(?:awd|fwd|rwd|2wd|4wd)$/i, word => word.toUpperCase());
  }
  if (name === 'configuration') {
    const label = item.variantLabel ?? configurationLabel(item);
    if (!item.selector) return label;
    const variant = item.model.replace(/\b(?:awd|fwd|rwd|2wd|4wd|ats|cts|xts|ct\d|xt\d|gx|gs|mdx|rdx|esv)\b/gi,
      word => word.toUpperCase());
    return label + ' · ' + variant;
  }
  return item.name;
}

const mileageTitle = /^(\d+) miles?(?: or (\d+) kilometers?)?$/i;
const distanceNumber = new Intl.NumberFormat('en-US');

// These headings recur for distinct components across catalog pages. Qualify
// them on direct opens too, even when the reader has no index page loaded.
// Keep the exact title lookup in catalog_search.go in sync.
const componentSeparator = ' · ';
const componentHeadings = new Set([
  'Parts and Labor', 'Specifications Quick Reference', 'Procedures (Service and Repair)',
  'Components (Description and Operation)', 'Mechanical (Specifications)', 'Scan Tool Data Definitions',
  'System Operation and Component Description', 'Index', 'Diagnostic Starting Point',
  'Fluid Types and Capacities (Specifications)', 'Adjustments', 'Specifications',
  'Diagnostic Trouble Codes', 'Service Precautions', 'Description and Operation',
]);

export function displayArticleTitle(title, component) {
  if (componentHeadings.has(title) && typeof component === 'string') {
    const name = component.trim();
    if (name && !title.toLowerCase().includes(name.toLowerCase()) && !/[:<>]|\/\/|\/api\//i.test(name))
      return name + componentSeparator + title;
  }
  if (!mileageTitle.test(title)) return title;
  return title.toLowerCase().replace(/\d+/g, number => distanceNumber.format(number));
}

function copiedComponentHeading(query) {
  const divider = query.lastIndexOf(componentSeparator);
  if (divider < 1) return;
  const suffix = query.slice(divider + componentSeparator.length).toLowerCase();
  for (const heading of componentHeadings) {
    if (heading.toLowerCase() !== suffix) continue;
    const displayed = displayArticleTitle(heading, query.slice(0, divider));
    if (displayed.toLowerCase() === query.toLowerCase()) return heading;
  }
}

function distanceQuery(query) {
  // A comma in a code or sentence is meaningful. Strip grouping only
  // from whole thousands typed alone or before a distance unit.
  return query.replace(/(^|\s)(\d{1,3}(?:,\d{3})+)(?=\s+(?:mi|miles?|km|kilometers?)\b|$)/gi,
    match => match.replaceAll(',', ''));
}

const articleSearchWhitespace = /\p{White_Space}+/u;

export function trimArticleSearch(value) {
  return value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '');
}

export function articleSearchParams(value) {
  const query = trimArticleSearch(value);
  if (copiedComponentHeading(query)) return { title: query };
  return [...query].length > 120 || query.split(articleSearchWhitespace).length > 8
    ? { title: query }
    : { q: distanceQuery(query) };
}

function articleTitleMatch(title) {
  // Match full titles with the same simple case folding as the API.
  const heading = copiedComponentHeading(title);
  const literal = title.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const exact = new RegExp(`^${literal}$`, 'iu');
  return item => exact.test(trimArticleSearch(item.title || '')) ||
    (heading && item.title === heading && exact.test(displayArticleTitle(item.title, item.component)));
}

export function prioritizeReadableTitle(items, query) {
  const { title, q } = articleSearchParams(query);
  const matches = articleTitleMatch(title ?? q);
  const titles = [];
  const others = [];
  for (const item of items) {
    const destination = item.availability === 'available' && matches(item) ? titles : others;
    destination.push(item);
  }
  return titles.length ? [...titles, ...others] : items;
}

export function filterArticles(items, query) {
  const { title, q } = articleSearchParams(query);
  if (title) return items.filter(articleTitleMatch(title));
  const words = q.toLocaleLowerCase().split(articleSearchWhitespace).filter(Boolean);
  return items.filter(item => {
    const text = [item.title, item.component, item.kind, item.service_schedule].filter(Boolean).join(' ').toLocaleLowerCase();
    return words.every(word => text.includes(word));
  });
}

function normalizedArticleText(value) {
  return String(value || '')
    .replace(/\u00a0/g, ' ')
    .replace(/\r\n?/g, '\n')
    .replace(/[ \t]+/g, ' ')
    .replace(/[ \t]*\n[ \t]*/g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function legacyParts(text) {
  const parts = [];
  const value = normalizedArticleText(text);
  const marker = /(?:^|\s)(NOTE|HINT|CAUTION|WARNING|IMPORTANT)\s*:\s*/gi;
  let cursor = 0;
  for (const match of value.matchAll(marker)) {
    const index = match.index + (match[0].startsWith(' ') ? 1 : 0);
    const before = value.slice(cursor, index).trim();
    if (before) parts.push({ type: 'text', text: before });
    parts.push({ type: 'callout', label: match[1].toUpperCase(), text: '' });
    cursor = match.index + match[0].length;
  }
  const remainder = value.slice(cursor).trim();
  if (remainder) {
    const last = parts.at(-1);
    if (last?.type === 'callout' && !last.text) last.text = remainder;
    else parts.push({ type: 'text', text: remainder });
  }
  return parts.length ? parts : [{ type: 'text', text: value }];
}

function readableParagraphs(text) {
  const value = String(text || '').trim();
  if (!value) return [];
  const sentences = value.split(/(?<=[.!?])\s+(?=[A-Z])/).filter(Boolean);
  if (sentences.length < 4) return [value];
  const paragraphs = [];
  let current = [];
  for (const sentence of sentences) {
    current.push(sentence.trim());
    if (current.length >= 3 || current.join(' ').length >= 520) {
      paragraphs.push(current.join(' '));
      current = [];
    }
  }
  if (current.length) paragraphs.push(current.join(' '));
  return paragraphs;
}

function appendLegacyPart(blocks, part) {
  if (part.type === 'text') {
    for (const paragraph of readableParagraphs(part.text)) blocks.push({ type: 'paragraph', text: paragraph });
  } else blocks.push(part);
}

function legacyLeadBlocks(text) {
  const value = normalizedArticleText(text);
  if (!value) return [];
  const blocks = [];
  // Source extracts commonly put section headings directly before prose.
  // Split only all-caps phrases followed by a normal sentence; the remaining
  // text stays in exactly the same order and remains source text.
  if (value.includes('\n')) {
    for (const paragraph of value.split(/\n{2,}/).map(part => part.trim()).filter(Boolean)) {
      for (const line of paragraph.split(/\n+/).map(part => part.trim()).filter(Boolean)) {
        if (/^[A-Z][A-Z0-9/&'().,\- ]{2,119}$/.test(line) && /[A-Z]/.test(line)) {
          blocks.push({ type: 'heading', text: line });
          continue;
        }
        for (const part of legacyParts(line)) {
          appendLegacyPart(blocks, part);
        }
      }
    }
    if (blocks.length) return blocks;
  }
  const sectionPattern = /(?:^|\s)((?:[A-Z][A-Z0-9/&'().-]*\s+){1,}[A-Z][A-Z0-9/&'().-]*)(?=\s+[A-Z][a-z])/g;
  const headings = [...value.matchAll(sectionPattern)];
  if (!headings.length && /^[A-Z][A-Z0-9/&'(). -]+$/.test(value)) {
    blocks.push({ type: 'heading', text: value });
    return blocks;
  }
  let cursor = 0;
  for (const match of headings) {
    const before = value.slice(cursor, match.index).trim();
    if (before) {
      for (const part of legacyParts(before)) appendLegacyPart(blocks, part);
    }
    blocks.push({ type: 'heading', text: match[1].trim() });
    cursor = match.index + match[0].length;
  }
  const remainder = value.slice(cursor).trim();
  if (remainder) {
    for (const part of legacyParts(remainder)) appendLegacyPart(blocks, part);
  }
  return blocks;
}

export function legacyArticleBlocks(body) {
  const value = normalizedArticleText(body);
  if (!value) return [];
  // Numbered steps are frequently flattened by the source extractor
  // (`1.Remove...2.Install...`). A number followed by an uppercase word is a
  // safe boundary here: decimals and dates do not match it, and embedded
  // identifiers such as DLC1. do not have a word boundary before the digit.
  const matches = [...value.matchAll(/\b(\d{1,2})\.\s*(?=[A-Z])/g)];
  if (!matches.length) return legacyLeadBlocks(value);
  const blocks = legacyLeadBlocks(value.slice(0, matches[0].index));
  for (const [index, match] of matches.entries()) {
    const start = match.index + match[0].length;
    const end = matches[index + 1]?.index ?? value.length;
    const text = value.slice(start, end).trim();
    blocks.push({ type: 'step', number: Number(match[1]), parts: legacyParts(text) });
  }
  return blocks;
}

// Legacy bodies can contain an introduction followed by a second projection of
// the same steps. Keep proven leading text; never guess at near-duplicate prose.
function legacyIntroductionBlocks(body, steps) {
  const blocks = legacyArticleBlocks(body);
  const firstStep = blocks.findIndex(block => block.type === 'step');
  if (firstStep !== -1) {
    const numbered = blocks.slice(firstStep);
    const normalized = text => normalizedArticleText(text).replace(/\s+/gu, ' ');
    const replay = numbered.length === steps.length && numbered.every((block, index) => {
      const step = steps[index];
      const ordinal = Number.isInteger(step.number) ? step.number : index + 1;
      const text = (block.parts || []).map(part => part.type === 'callout'
        ? `${part.label}: ${part.text}` : part.text).join(' ');
      const variants = [
        [step.action || step.heading, ...(step.instructions || [])],
        step.instructions || [],
      ].map(parts => normalized(parts.filter(part => typeof part === 'string').join(' ')));
      return block.type === 'step' && block.number === ordinal &&
        variants.some(variant => variant && variant === normalized(text));
    });
    // An unrelated numbered list is body text, not a replay. Leading-text
    // parsing retains its literal ordinals/parts without a fake step projection.
    return replay ? blocks.slice(0, firstStep) : legacyLeadBlocks(body);
  }

  const words = [...body.matchAll(/\S+/gu)];
  const sequences = [
    steps.flatMap(step => [step.action || step.heading, ...(step.instructions || [])]),
    steps.flatMap(step => step.instructions || []),
  ].map(parts => parts.filter(part => typeof part === 'string').join(' ').match(/\S+/gu) || [])
    .filter(sequence => sequence.length > 0)
    .sort((a, b) => b.length - a.length);
  for (const sequence of sequences) {
    const start = words.length - sequence.length;
    if (start >= 0 && sequence.every((word, index) => word === words[start + index][0])) {
      return legacyArticleBlocks(body.slice(0, words[start].index));
    }
  }
  return blocks;
}

// Some manuals use uncaptioned tables to lay out one task, then put
// its illustration and substeps in the two cells of the following table.
function layoutRows(block) {
  if (block?.type !== 'table' || block.columns?.length || block.label || block.caption ||
      block.images?.length || !Array.isArray(block.rows) || !block.rows.length || !block.rows.every(Array.isArray)) return null;
  return block.rows;
}

function listRow(row) {
  const cells = row.length === 3 && row[0] === '' ? row.slice(1) : row;
  if (cells.length !== 2 || typeof cells[0] !== 'string' || typeof cells[1] !== 'string' || !cells[1]) return null;
  if (cells[0] === '•') return { type: 'unordered_list', items: [cells[1]] };
  const number = /^([1-9]\d{0,3})\.$/.exec(cells[0]);
  if (number) return { type: 'ordered_list', start: Number(number[1]), items: [cells[1]] };
  return null;
}

function layoutCell(cell, field) {
  return cell && typeof cell === 'object' && !cell.text && Array.isArray(cell[field]) &&
    Object.keys(cell).every(key => key === 'text' || key === field);
}

function detailRow(row) {
  const list = listRow(row);
  if (list) return [list];
  // A short note can span the space reserved for a substep number.
  const first = row[0];
  const note = row.at(-1);
  if (typeof note === 'string' && /^(?:note|notice|caution|warning|important):/i.test(note) &&
      (row.length === 1 || (row.length === 2 && first?.colspan === 2 && !first.text &&
       Object.keys(first).every(key => key === 'text' || key === 'colspan'))))
    return [{ type: 'paragraph', text: note }];
  if (row.length > 3 || !row.slice(0, -1).every(cell => cell === '') || !layoutCell(note, 'blocks')) return null;
  return note.blocks.flatMap(procedureDetail);
}

function procedureDetail(block) {
  const rows = layoutRows(block);
  if (!rows) return [block];
  const parts = rows.map(detailRow);
  return parts.every(part => part?.length) ? parts.flat() : [block];
}

function stepTitle(block) {
  const rows = layoutRows(block);
  if (rows?.length !== 1 || rows[0].length !== 2) return null;
  const list = listRow(rows[0]);
  if (list?.type !== 'ordered_list') return null;
  const match = /^([A-Za-z0-9 /-]+) - (Remove|Install|Lift|Disconnect|Connect|Refill|Check|Reset)(?: \((?!CLICK HERE\))([^)]+)\))?(?: \(CLICK HERE\))?$/i.exec(list.items[0]);
  if (!match) return null;
  const [, part, action, condition] = match;
  const component = part.replace(/\b[A-Z][a-z]+\b/g, word => word.toLowerCase());
  let text = action + ' the ' + component;
  if (component === 'all removed parts' && action === 'Install') text = 'Reinstall all removed parts';
  if (component === 'after install' && action === 'Check') text = 'Check after installation';
  if (condition) text += ' (' + condition + ')';
  return { ...list, items: [{ text: text + '.', blocks: [] }] };
}

function stepDetails(block) {
  const rows = layoutRows(block);
  if (rows?.length !== 1 || rows[0].length !== 2) return null;
  const [picture, detail] = rows[0];
  if (picture !== '' && !layoutCell(picture, 'images')) return null;
  if (detail !== '' && !layoutCell(detail, 'blocks')) return null;
  // The paired thumbnail and full view are identical references in a single
  // image slot. Keep distinct captions, layout labels and later placements.
  const images = picture.images || [];
  const figures = images.filter((image, index) => !index || image?.status !== 'available' ||
    JSON.stringify(image) !== JSON.stringify(images[index - 1]));
  const steps = (detail.blocks || []).flatMap(procedureDetail);
  return [...figures.map(image => ({ ...image, type: 'image' })), ...steps];
}

function separateStepNote(item) {
  const text = typeof item === 'string' ? item : item?.text;
  if (typeof text !== 'string' || item.article_links?.length || item.images?.length || item.asset_id || item.image_id) return item;
  const inline = /[.!?]\s+((?:note|notice|warning|danger|caution|important):\s+\S[\s\S]*)$/i.exec(text);
  if (inline) {
    const value = typeof item === 'string' ? {} : item;
    return { ...value, text: text.slice(0, inline.index + 1),
      blocks: [{ type: 'paragraph', text: inline[1] }, ...(value.blocks || [])] };
  }
  if (!item.blocks?.length) return item;
  const note = /\s+(note|notice|warning|caution|important):\s*$/i.exec(item.text);
  if (!note) return item;
  const rows = layoutRows(item.blocks[0]);
  if (!rows) return item;
  const bullets = rows.map(listRow);
  if (!bullets.every(b => b?.type === 'unordered_list')) return item;
  return { ...item, text: item.text.slice(0, note.index), blocks: [
    { type: 'paragraph', text: note[1] + ':' },
    { type: 'unordered_list', items: bullets.flatMap(list => list.items) },
    ...item.blocks.slice(1),
  ] };
}

// Convert the generic all-model applicability grid only when every other
// qualifier is unrestricted. Brand, VIN, equipment and date exceptions keep
// the full table, including its original spans.
function modelYearRange(block) {
  const rows = layoutRows(block);
  if (rows?.length !== 3) return null;
  const [labels, limits, values] = rows;
  const plainText = cell => {
    if (typeof cell === 'string') return cell;
    return cell && Object.keys(cell).every(key => ['text', 'rowspan', 'colspan', 'table_header', 'header_scope'].includes(key))
      ? cell.text : null;
  };
  if (labels.map(plainText).join('|') !== 'Brand:|Model:|Model Year:|VIN:|Engine:|Transmission:' ||
      limits.map(plainText).join('|') !== 'from|to|from|to' || values.length !== 7 || values[2]?.colspan !== 2 ||
      !values.every((value, index) => index === 2 || plainText(value) === 'All')) return null;
  const years = /^(\d{4})\s*-\s*(\d{4})$/.exec(plainText(values[2]));
  if (!years || years[2] < years[1]) return null;
  return { type: 'paragraph', text: 'Model years ' + years[1] + '–' + years[2] + '.' };
}

const sectionNames = new Map([
  ['issue/concern', 'Symptoms'], ['condition/concern', 'Symptoms'], ['condition', 'Condition'],
  ['cause', 'Cause'], ['correction', 'Correction'], ['supersession note', 'Bulletin update'],
  ['recommendation/instructions', 'Recommended steps'], ['recommended actions / guidance', 'Recommended steps'],
  ['special tools', 'Special tools'], ['tools required', 'Tools required'],
  ['dedicated service tools', 'Special tools'], ['required equipment', 'Required equipment'],
  ['fastener tightening values', 'Fastener tightening values'],
  ['warranty coverage', 'Warranty coverage'], ['component availability', 'Component availability'],
  ['component ordering details', 'Component ordering details'], ['coverage details', 'Coverage details'],
  ['good photo examples', 'Good photo examples'], ['poor photo examples', 'Poor photo examples'],
]);

function plainParagraph(block) {
  return block?.type === 'paragraph' && typeof block.text === 'string' && !block.images?.length &&
    !block.article_links?.length && !block.target_article_id && !block.asset_id && !block.image_id;
}

function guideParagraph(block) {
  const text = block.text.trim();
  const heading = sectionNames.get(text.toLowerCase());
  if (heading) return { ...block, type: 'heading', text: heading };
  // Preserve the related procedure and model scope when the provider's
  // inline control has no working Workshop destination.
  const reference = /^click here\s+(\d{4}\s*-\s*\d{4} MY [^;]+);\s+(.+?)\+?$/i.exec(text);
  if (reference) return { ...block, type: 'callout', label: 'Related procedure',
    text: reference[2] + ' (' + reference[1] + ')' };
  return block;
}

// Mark copies before filtering and regrouping. A symbol follows object spreads
// without becoming a source field in the table recognizers or serialized data.
export const workshopRole = Symbol('Workshop layout');
const blockRoles = new Map([
  ['heading', 'section'], ['paragraph', 'reading'], ['link', 'reference'],
  ['step', 'instruction'], ['ordered_list', 'sequence'], ['unordered_list', 'checklist'],
  ['callout', 'notice'], ['image', 'diagram'], ['table', 'grid'],
]);

function workshopBlocks(document) {
  const { blocks, workshop_layout: roles } = document ?? {};
  if (!Array.isArray(blocks)) return [];
  if (!Array.isArray(roles) || roles.length !== blocks.length) return blocks;
  return blocks.map((block, index) => {
    const role = roles[index];
    if (role && (role === blockRoles.get(block?.type) || role === 'summary' && block?.type === 'paragraph'))
      return { ...block, [workshopRole]: role };
    return block;
  });
}

function bulletinSearchTerms(blocks, index) {
  const heading = blocks[index];
  if (!index || !plainParagraph(heading) || heading.href || heading.text !== 'Additional SI Keywords') return false;
  const terms = blocks[index + 1];
  if (!plainParagraph(terms) || terms.href || (blocks[index + 2] && blocks[index + 2].type !== 'table')) return false;
  // These bulletins append a plain search vocabulary. Keep sentences,
  // instructions, standalone numeric values and any ambiguous material.
  return /^[A-Za-z0-9]+(?: [A-Za-z0-9]+){7,}$/.test(terms.text) &&
    !/\b(?:\d+|if|when|before|after|unless|never|must|should|only|danger|warning|caution|notice|avoid|do|the|be|not)\b/i.test(terms.text);
}

function serviceText(block) {
  return plainParagraph(block) && !block.href && !block.caption && !block.label &&
    block[workshopRole] !== 'summary' ? block.text : '';
}

function toolLabel(block) {
  return /^- J \d{5}(?:-\d{1,2})?(?: [A-Za-z0-9][^:;.!?\r\n]*)?$/.test(serviceText(block));
}

function serviceBullet(block) {
  return /^\^ [A-Za-z]/.test(serviceText(block));
}

function inspectionParagraph(block) {
  const text = serviceText(block);
  return /^(?:\^ )?Inspect \S/.test(text) && !/[.!?]\s+\S/.test(text);
}

function serviceListEnd(blocks, start) {
  // Rewrites can drop bullet marks. Look for separate groups of marked
  // inspections with unmarked inspection sentences between them.
  if (inspectionParagraph(blocks[start]) && !inspectionParagraph(blocks[start - 1])) {
    let end = start;
    let markedGroups = 0;
    while (inspectionParagraph(blocks[end])) {
      if (serviceBullet(blocks[end]) && !serviceBullet(blocks[end - 1])) markedGroups++;
      end++;
    }
    // Never take the first bullet from an adjoining list.
    if (markedGroups >= 2 && !(serviceBullet(blocks[end - 1]) && serviceBullet(blocks[end]))) return end;
  }
  let end = start;
  while (serviceBullet(blocks[end])) end++;
  return end;
}

function serviceList(items) {
  // Some indexes repeat the item name at the end of a shared menu path.
  // Only collapse exact duplicates across a complete run of plain bullets.
  const menuEntry = /^([A-Za-z][A-Za-z ,/&-]*) See: ([A-Za-z &-]+, [A-Za-z &/-]+ > [A-Za-z ,/&-]+) > \1$/;
  const references = items.map(text => menuEntry.exec(text));
  const path = references[0]?.[2];
  if (path && !/\b(?:if|when|only|except|before|after|without|unless|warning|danger|caution)\b/i.test(path) &&
      references.every(match => match?.[2] === path))
    items = references.map(match => match[1]);
  return { type: 'unordered_list', items, [workshopRole]: 'checklist' };
}

const proseFields = new Set(['type', 'text', 'block_id', 'source_order', 'evidence_ids', 'source_locator']);
const substepFields = new Set([...proseFields, 'number']);

function splitFirstSubstep(blocks, index) {
  const parent = blocks[index - 1], { number } = blocks[index];
  if (!Number.isSafeInteger(number) || number < 1 || parent?.number !== number ||
      parent[workshopRole] !== 'instruction' || !/\b(?:order|sequence|as follows)\b[^:\r\n]*:$/i.test(parent.text) ||
      !Number.isSafeInteger(parent.source_order) || parent.source_order < 1) return false;

  // An older projection split N.1. into another step N and text starting
  // with "1.". Require adjacent source rows, even after reader filtering.
  const run = blocks.slice(index - 1, index + 3);
  if (run.length !== 4 || !run.every((row, offset) =>
    row?.source_order === parent.source_order + offset && typeof row.text === 'string' &&
    Object.keys(row).every(key => substepFields.has(key)))) return false;
  return run.slice(1).every((part, offset) => {
    const prefix = offset === 0 ? '1.' : `${number}.${offset + 1}. `;
    return part[workshopRole] === (offset === 0 ? 'instruction' : 'reading') &&
      part.text.startsWith(prefix) && /^The [A-Za-z0-9][A-Za-z0-9 /-]*$/.test(part.text.slice(prefix.length));
  });
}

function procedureLayout(blocks, canonical) {
  const result = [];
  for (let i = 0; i < blocks.length; i++) {
    const block = blocks[i];
    const step = stepTitle(block);
    if (step) {
      let detail;
      while ((detail = stepDetails(blocks[i + 1]))?.length) {
        step.items[0].blocks.push(...detail);
        i++;
      }
      if (block[workshopRole]) step[workshopRole] = 'sequence';
      result.push(step);
    } else if (block?.type === 'ordered_list' && Array.isArray(block.items)) {
      result.push({ ...block, items: block.items.map(separateStepNote) });
    } else if (layoutRows(block)?.length === 1 && block.rows[0].length === 1 && stepTitle(blocks[i + 1])) {
      for (const part of procedureDetail(block)) {
        const role = block[workshopRole] && blockRoles.get(part?.type);
        result.push(role ? { ...part, [workshopRole]: role } : part);
      }
    } else if (canonical && block?.type === 'step' && splitFirstSubstep(blocks, i)) {
      const { number, ...part } = block;
      result.push({ ...part, type: 'paragraph', text: `${number}.1. ${part.text.slice(2)}`, [workshopRole]: 'reading' });
    } else if (bulletinSearchTerms(blocks, i)) {
      i++;
    } else if (serviceText(block) === '^ Tools Required' && toolLabel(blocks[i + 1]) && toolLabel(blocks[i + 2])) {
      result.push(guideParagraph({ ...block, text: block.text.slice(2) }));
      const tools = [];
      while (toolLabel(blocks[i + 1])) {
        i++;
        tools.push(blocks[i].text.slice(2));
      }
      result.push(serviceList(tools));
    } else if (plainParagraph(block)) {
      const end = serviceListEnd(blocks, i);
      if (end > i + 1) {
        result.push(serviceList(blocks.slice(i, end).map(item => item.text.replace(/^\^ /, ''))));
        i = end - 1;
      } else result.push(guideParagraph(block));
    } else {
      const years = modelYearRange(block);
      if (years && block[workshopRole]) years[workshopRole] = 'reading';
      result.push(years ?? block);
    }
  }
  return result;
}

const taskHeading = /^(?:(?:steps|procedure) for (removal|installation|draining|filling|bleeding)|(removal|installation|draining|filling|bleeding) procedure)$/i;
const requiredAction = new Map([
  ['installed', 'Install'], ['removed', 'Remove'], ['started', 'Start'], ['replaced', 'Replace'],
  ['lubricated', 'Lubricate'], ['filled', 'Fill'], ['disconnected', 'Disconnect'], ['connected', 'Connect'],
  ['tightened', 'Tighten'], ['inspected', 'Inspect'], ['cleaned', 'Clean'], ['fitted', 'Fit'],
]);

function directInstruction(value) {
  const text = typeof value === 'string' ? value : value?.text;
  if (typeof text !== 'string') return value;
  // Only a mandatory, simple opening clause can be made imperative. Keep
  // locations, tool details, callout numbers and subsequent sentences intact.
  const clause = /^The ([\w ()/-]{1,95}) must be ([a-z]+)(?=[.]| (?:with|along with|to|on|in|from|using|before|after) )/.exec(text);
  let direct = text;
  if (clause && !/\b(?:if|unless|not|never|that|which|when|whether|until|or|while|only|without)\b/i.test(clause[1])) {
    const verb = requiredAction.get(clause[2]);
    if (verb) direct = verb + ' the ' + clause[1] + text.slice(clause[0].length);
  } else if (text === 'Bring the vehicle down.') {
    direct = 'Lower the vehicle.';
  } else {
    // A lifting reference belongs with the action it explains.
    direct = text.replace(/^(?:Lift and secure|Raise and support) the vehicle, then consult (Lifting and Jacking[^.]+)\.$/,
      'Follow $1 to raise and support the vehicle.');
  }
  if (direct === text) return value;
  if (value.article_links?.some(link => !direct.includes(link.label))) return value;
  return typeof value === 'string' ? direct : { ...value, text: direct };
}

function procedureBlock(block, canonical) {
  // Applying legacy phrasing to published instructions can undo their rewrite.
  if (!canonical && block?.type === 'ordered_list' && Array.isArray(block.items))
    return { ...block, items: block.items.map(directInstruction) };
  if (!canonical && block?.type === 'step') return directInstruction(block);
  if (!['heading', 'paragraph'].includes(block?.type) || block.article_links?.length ||
      block.target_article_id || block.images?.length) return block;
  if (canonical && block[workshopRole] === 'reading' &&
      /^\^ If [^,;:!?\r\n]+, [^;:!?\r\n]+\.$/.test(serviceText(block)) && !/\.\s/.test(block.text))
    return { ...block, text: block.text.slice(2) };
  const match = taskHeading.exec(block.text);
  if (!match) return block;
  const action = match[1] || match[2];
  return { ...block, type: 'heading', text: action[0].toUpperCase() + action.slice(1).toLowerCase() };
}

function generatedTaskSummary(block, text, blocks) {
  if (!block.block_id?.startsWith('full-prose:introduction:') ||
      !/^This (?:article|document) (?:provides|describes|details|covers) the [^.]*\bprocedures?\b[^.]*\.$/i.test(text))
    return false;
  // Omit boilerplate only when the actual procedure follows. Retain scope,
  // warnings, specifications and any additional sentences.
  if (/\d|[;:]|\b(?:if|except|only|must|never|required|single-use|not|without|before|after|unless|warning|caution|safety|applies|equipped|special)\b/i.test(text))
    return false;
  return blocks.some(item => item?.type === 'ordered_list' || item?.type === 'step');
}

// Browser-printed bulletins repeat a timestamped title and page count. A
// fraction is only a page mark in a complete run of these exact pairs.
function printedBulletin(blocks, title) {
  const text = block => plainParagraph(block) && !block.href ? block.text : null;
  const first = text(blocks[0]);
  if (!first) return blocks;
  const header = /^\d{1,2}\/\d{1,2}\/\d{2}, \d{1,2}:\d{2} [AP]M (\d{2} \d{2} \d{2})_(\S.*)$/.exec(first);
  if (!header) return blocks;
  const marker = /^(about:blank )?1\/([1-9]\d*)$/.exec(text(blocks[1]));
  if (!marker || marker[2] === '1') return blocks;
  const [, id, name] = header;
  const label = normalizedArticleText(name).toLowerCase() === normalizedArticleText(title).toLowerCase()
    ? 'Bulletin ' + id : id + componentSeparator + name;
  const last = text(blocks.at(-1));
  const copyright = /^Copyright ©\d{4} .+\.$/.test(last) ? last : null;
  const visible = [];
  let page = 0;
  for (let index = 0; index < blocks.length; index++) {
    if (text(blocks[index]) !== first) {
      visible.push(blocks[index]);
      continue;
    }
    page++;
    if (text(blocks[index + 1]) !== (marker[1] || '') + page + '/' + marker[2]) return blocks;
    if (page === 1) visible.push({ ...blocks[index], text: label });
    else if (copyright && text(blocks[index - 1]) === copyright) visible.pop();
    index++;
  }
  if (page !== Number(marker[2])) return blocks;

  // Prefer the bulletin's own headings. The normal introduction cleanup can
  // now compare its title with the reader's title, just as for a fresh import.
  if (/^arrow_back\s*print\s*share\s*star_border$/.test(text(visible[1]))) visible.splice(1, 1);
  const [, code, heading] = visible;
  if (code?.type === 'heading' && code.text === 'SIB ' + id &&
      heading?.type === 'heading' && heading.text === name) visible.shift();
  return visible;
}

function readerParagraph(block) {
  if (typeof block?.text !== 'string' ||
      (block.type !== 'paragraph' && block[workshopRole] !== 'service-step' && block[workshopRole] !== 'alert')) return block;
  if (/^Note:\s/.test(serviceText(block))) {
    const text = block.text.replace(/\bdissatisfaction\.Not\b/g, 'dissatisfaction. Not')
      .replace(/\b([Aa] reset procedure) in not necessary\./g, '$1 is not necessary.');
    if (text !== block.text) return { ...block, text };
  }
  // Some PDF fonts encode bullets and check marks as private-use characters.
  // Keep captions and notices recognizable by starting with their label.
  const marker = /^\s*([\uf0b7\uf0fc])\s*(?=\S)/u.exec(block.text);
  if (!marker) return block;
  const body = block.text.slice(marker[0].length);
  const symbol = marker[1] === '\uf0fc' ? '✓ ' : '• ';
  const prefix = /^(?:fig(?:ure)?\b|(?:warning|danger|caution|important|notice|note|hint):)/i.test(body) ? '' : symbol;
  const visible = { ...block, text: prefix + body };
  if (Array.isArray(block.article_links)) {
    // A printed marker can be inside the link while its leading space is outside.
    // Check uniqueness before replacing it so a second occurrence cannot inherit the link.
    const markerStart = block.text.indexOf(marker[1]);
    visible.article_links = block.article_links.flatMap(link => {
      const label = link?.label;
      if (typeof label !== 'string' || !label.includes(marker[1])) return [link];
      const start = block.text.indexOf(label);
      if (start < 0 || start > markerStart) return [link];
      const labelBody = label.slice(marker[0].length - start);
      if (!labelBody || block.text.lastIndexOf(label) !== start) return [];
      return [{ ...link, label: prefix + labelBody }];
    });
  }
  return visible;
}

function publicationMark(block) {
  const text = serviceText(block).trim();
  return /^(?:Document ID|Document identifier|Identifier for document|ID of this document):\s*\d+\.?$/i.test(text) ||
    /^(?:Document number(?::\s*|\s+)\d+\.?|Page \d+ of \d+)$/i.test(text) ||
    /^(?:The\s+)?(?:ID|identifier|number)\s+(?:for|of)\s+this\s+document\s+is\s+\d+\.?$/i.test(text) ||
    /^(?:(?:The\s+)?document|This\s+document['’]s)\s+(?:ID|identifier|number)\s+is\s+\d+\.?$/i.test(text);
}

// Only collapse text-only title repeats in the introduction. Titles elsewhere
// can identify sections, and even a repeated heading can carry a diagram.
function readerBlocks(blocks, title) {
  if (!blocks.length) return blocks;
  const heading = normalizedArticleText(title).toLowerCase();
  const substantive = blocks.some(block => !publicationMark(block) &&
    (!['paragraph', 'heading'].includes(block?.type) || normalizedArticleText(block.text).toLowerCase() !== heading));
  return blocks.filter((block, index) => {
    if (substantive && publicationMark(block)) return false;
    if (index < 4 && plainParagraph(block) && /^(?:heading|topic|re|subject):$/i.test(block.text.trim()) &&
        plainParagraph(blocks[index + 1]) &&
        (blocks[index + 2]?.type === 'table' ||
         (plainParagraph(blocks[index + 2]) && blocks[index + 3]?.type === 'table'))) return false;
    if (index === 0 && plainParagraph(block) && blocks[1]?.type === 'heading' &&
        normalizedArticleText(blocks[1].text) === normalizedArticleText(block.text)) return false;
    if (index > 1 || !['paragraph', 'heading'].includes(block?.type) || block.href || block.asset_id || block.image_id ||
        block.images?.length || block.article_links?.length || block.target_article_id) return true;
    const text = normalizedArticleText(block.text);
    if (index === 0 && (generatedTaskSummary(block, text, blocks) ||
        text === 'This article describes the service information that follows.' ||
        text === 'This article describes service information.')) return false;
    return !heading || text.toLowerCase() !== heading;
  }).map(readerParagraph);
}

function serviceScheduleBlocks(blocks) {
  // The maintenance adapter appends an operation or component ID to each
  // level 2/3 heading. Only remove matching name-and-ID pairs in the summary.
  const headings = new Map();
  const result = [];
  for (const block of blocks) {
    if (block?.type === 'heading' && [2, 3].includes(block.level)) {
      const match = /^(.+) \((\d+)\)$/.exec(block.text);
      if (match) {
        headings.set(block.text.toLowerCase(), match[1].length);
        result.push({ ...block, text: match[1] });
        continue;
      }
    }
    result.push(block);
  }
  const lead = result[0];
  if (lead?.type === 'paragraph' && typeof lead.text === 'string' && !lead.article_links?.length) {
    let text = lead.text.replace(/\b(?<![.,])\d{4,7} miles?(?: or \d{4,7} kilometers?)?\b/gi, displayArticleTitle);
    for (const [label, length] of headings) {
      const start = text.toLowerCase().indexOf(label);
      if (start >= 0 && (start === 0 || /\s/.test(text[start - 1])))
        text = text.slice(0, start + length) + text.slice(start + label.length);
    }
    result[0] = { ...lead, text };
  }

  // Inline terms without a Workshop destination split one note into several
  // blocks. Rejoin only plain fragments, leaving links and illustrations intact.
  const joined = [];
  const plain = block => block && typeof block.text === 'string' && !block.images?.length &&
    !block.article_links?.length && !block.target_article_id;
  const note = block => plain(block) && block.type === 'callout' && block.label === 'Notes';
  for (let i = 0; i < result.length; i++) {
    const block = result[i];
    const term = result[i + 1];
    const tail = result[i + 2];
    if (note(block) && plain(term) && term.type === 'link' && note(tail)) {
      const text = [block.text.trim(), term.text.trim(), tail.text.trim()].join(' ').replace(/ ([,.;:!?])/g, '$1');
      result[i + 2] = { ...block, text };
      i++;
    } else if (block?.type === 'callout' && block.label === 'Notes') {
      joined.push({ ...block, label: 'Maintenance note' });
    } else joined.push(block);
  }

  // Resolve codes from this schedule only. Keep any additional footnote text,
  // unrecognized definitions and conflicting codes visible in the reader.
  const footnotes = joined.filter(block => block?.type === 'callout' && block.label === 'Footnote');
  const legend = footnotes.length === 1 && plain(footnotes[0]) ? footnotes[0] : null;
  if (!legend) return joined;
  const definitions = new Map();
  const names = new Map([
    ['service', 'Service warranty requirement'],
    ['emission', 'Emissions warranty requirement'],
    ['service and emission', 'Service and emissions warranty requirement'],
  ]);
  let canOmitLegend = true;
  for (const row of legend.text.split(/<br\s*\/?>|\r?\n/i)) {
    if (!row.trim()) continue;
    const key = /^\(([A-Z])\)\s*=?\s*(.*)$/.exec(row.trim());
    if (!key) {
      canOmitLegend = false;
      continue;
    }
    const [, code, meaning] = key;
    const match = /^(?:Both )?(Service(?: and Emissions?)?|Emissions?) Warranty\s*Requirements?\.?$/i.exec(meaning);
    const name = match && names.get(match[1].toLowerCase().replace(/s$/, ''));
    if (!name || definitions.has(code) && definitions.get(code) !== name) {
      canOmitLegend = false;
      definitions.set(code, null);
    } else definitions.set(code, name);
  }

  let expanded = false;
  const resolved = joined.map(block => {
    if (block?.type !== 'callout' || block.label !== 'Warranty') return block;
    const name = plain(block) && definitions.get(block.text.trim());
    if (!name) {
      canOmitLegend = false;
      return block;
    }
    expanded = true;
    return { ...block, label: 'Warranty requirement', text: name };
  });
  return canOmitLegend && expanded ? resolved.filter(block => block !== legend) : resolved;
}

// Page markers identify sheets only in a complete sequence of marker/image
// pairs. A page footer in a procedure cannot identify an illustration.
function diagramSheets(blocks, title) {
  const first = blocks[0];
  const start = first?.type === 'heading' ? 1 : 0;
  const total = (blocks.length - start) / 2;
  if (!total || !Number.isInteger(total)) return blocks;
  if (start && (normalizedArticleText(first.text).toLowerCase() !== normalizedArticleText(title).toLowerCase() ||
      first.images?.length || first.asset_id || first.image_id || first.article_links?.length || first.target_article_id))
    return blocks;
  const sheets = blocks.slice(0, start);
  for (let i = start; i < blocks.length; i += 2) {
    const marker = blocks[i], image = blocks[i + 1];
    const number = (i - start) / 2 + 1;
    if (!plainParagraph(marker) || normalizedArticleText(marker.text).toLowerCase() !== 'page ' + number + ' of ' + total ||
        image?.type !== 'image' || image.status !== 'available' || !(image.asset_id || image.image_id))
      return blocks;
    // The reader uses placement alt text as its caption only when neither the
    // placement nor the media record supplies an authored caption.
    const label = total === 1 ? normalizedArticleText(title) || 'Diagram' : 'Diagram sheet ' + number + ' of ' + total;
    const alt = !image.alt || /^(?:(?:Article|Service) illustration|Image)$/i.test(image.alt) ? label : image.alt;
    sheets.push({ ...image, alt, [workshopRole]: 'diagram' });
  }
  return sheets;
}

// A circuit sheet may repeat the same code at several points. Present each
// distinct key once, retaining the authored order and any differing meanings.
function diagramKey(blocks) {
  const [image] = blocks;
  if (image?.type !== 'image' || image.status !== 'available' || blocks.length < 4) return blocks;
  const rows = [];
  const seen = new Set();
  for (const block of blocks.slice(1)) {
    if (!plainParagraph(block)) return blocks;
    const label = /^\(([A-Z0-9_/-]{1,32})\) ([A-Z0-9][a-zA-Z0-9_/-]*(?: [A-Z0-9][a-zA-Z0-9_/-]*){0,5})$/.exec(block.text);
    if (!label) return blocks;
    if (!seen.has(block.text)) rows.push([label[1], label[2]]);
    seen.add(block.text);
  }
  return [image, { type: 'table', caption: 'Diagram key', columns: ['Code', 'Description'], rows,
    [workshopRole]: 'grid' }];
}

function splitReadingBlock(block) {
  if (block?.[workshopRole] !== 'reading') return block;
  const text = serviceText(block);
  if (text.length < 520 || Object.keys(block).some(key => !proseFields.has(key)) ||
      !/^[A-Z]/.test(text) || !/[.!?]\s*$/.test(text) || /^fig(?:ure)?s?\b/i.test(text) ||
      /[\r\n]|(?:^|\s)(?:warning|danger|caution|important|notice|note|hint)\s*:/i.test(text)) return block;

  // Skip sentence-like punctuation inside an aside or a quotation.
  if (/[([“"][^()[\]“”"]*[a-z]{4}[.!?] +[A-Z(]/.test(text)) return block;

  // Avoid breaks at numbers, initials, units and abbreviations or before
  // a figure reference that might then look like a standalone PDF caption.
  const boundary = /(?<![\w.])([a-z]{4,})[.!?] +(?!(?:Fig(?:ure)?s?)\b)(?=[A-Z][a-z]|[A-Z]{2,} [A-Za-z]|\([A-Z][a-z]+ [a-z])/g;
  const paragraphs = [];
  let start = 0;
  for (const match of text.matchAll(boundary)) {
    if (/^(?:approx|assy|spec|incl|excl|diag|temp|misc|cont|dept)$/.test(match[1])) continue;
    const end = match.index + match[0].length;
    // Keep short sentences together and leave enough text for the last paragraph.
    if (end - start < 180 || text.length - end < 180) continue;
    paragraphs.push({ ...block, text: text.slice(start, end) });
    start = end;
  }
  if (!start) return block;
  paragraphs.push({ ...block, text: text.slice(start) });
  return paragraphs;
}

// Semantic fields describe the reading order. Image placements and article
// destinations remain bound to the authorized blocks for this revision.
function universalBlocks(article, document) {
  const data = article.document?.universal_article;
  if (!data || data.schema_version !== '1.0' || article.content_origin !== 'canonical' ||
      typeof data.title !== 'string' || !data.title.trim() ||
      !['procedure', 'diagnostic', 'tsb', 'specification', 'maintenance', 'theory'].includes(data.doc_type) ||
      !document.length || article.source_body_preview) return null;

  const { applicability, identifiers, specifications, tools_and_materials: tools, tsb_context: bulletin } = data;
  const workflows = data.diagnostic_workflows ?? [], procedures = data.service_procedures ?? [];
  const media = data.media ?? [], theory = data.system_theory ?? [], circuits = data.pinouts_and_circuits ?? [];
  const alerts = data.safety_and_alerts ?? [];
  const records = values => Array.isArray(values) &&
    values.every(row => row && typeof row === 'object' && !Array.isArray(row));
  if (![workflows, procedures, media, theory, circuits, alerts, tools?.special_tools ?? [],
        bulletin?.affected_parts ?? [], specifications?.torque ?? [], specifications?.electrical_and_testing ?? [],
        specifications?.mechanical_and_fluids ?? []].every(records) ||
      ![...workflows, ...procedures].every(group => records(group.steps) && group.steps.every(step =>
        Number.isInteger(step.step) && step.step > 0 && typeof step.action === 'string' && step.action.trim())) ||
      media.some(item => !records(item.callouts ?? [])) || circuits.some(row => !records(row.pins))) return null;

  const strings = values => values == null || Array.isArray(values) && values.every(item => typeof item === 'string');
  if (![data.prerequisites, data.post_service_verification, tools?.standard_tools, tools?.consumables,
        tools?.one_time_use_parts].every(strings) || theory.some(item => !Array.isArray(item.points) || !strings(item.points)) ||
      alerts.some(alert => !alert.text || !['danger', 'warning', 'caution', 'note'].includes(alert.severity)) ||
      workflows.some(group => !strings(group.decision_notes)) ||
      procedures.some(group => group.steps.some(step => !strings(step.inline_specs) || !strings(step.tool_refs)))) return null;

  const placements = new Map(), references = [];
  const hasBindings = part => part?.images?.length || part?.asset_id || part?.image_id ||
    part?.article_links?.length || part?.target_article_id || part?.href;
  const richCell = cell => hasBindings(cell) || cell?.rowspan > 1 || cell?.colspan > 1 ||
    cell?.blocks?.some(child => !plainParagraph(child) || child.href || child.blocks?.length);
  for (const block of document) {
    // Nested placements and merged cells cannot be flattened into simple rows.
    if (block.type === 'image') {
      if (!block.block_id || placements.has(block.block_id) || block.figure_layout) return null;
      placements.set(block.block_id, block);
    } else if (block.images?.length || block.asset_id || block.image_id ||
        block.items?.some(item => hasBindings(item) || item?.blocks?.length) ||
        block.columns?.some(richCell) || block.rows?.some(row => (row?.cells ?? row)?.some?.(richCell))) return null;
    if (block.article_links?.length || block.target_article_id) references.push(block);
  }
  const illustrations = new Map(media.map(item => [item.ref_id, item]));
  if (illustrations.size !== media.length || placements.size !== media.length ||
      media.some(item => !placements.has(item.ref_id))) return null;

  const blocks = [];
  function add(type, props, role = blockRoles.get(type)) {
    blocks.push({ type, ...props, [workshopRole]: role });
  }
  function heading(text) {
    if (text && text !== data.title) add('heading', { text });
  }
  function paragraph(text, role) {
    if (text) add('paragraph', { text }, role);
  }
  function list(label, values) {
    if (!values?.length) return;
    heading(label);
    add('unordered_list', { items: values });
  }
  function table(label, rows, fields) {
    if (!rows?.length) return;
    const shown = Object.keys(fields).filter(key => rows.some(row => row[key]));
    if (!shown.length) return;
    add('table', { label, columns: shown.map(key => fields[key]),
      rows: rows.map(row => shown.map(key => row[key] || '')) });
  }
  function illustrate(id) {
    const item = illustrations.get(id);
    if (!item) return;
    const placement = placements.get(id);
    add('image', { ...placement, caption: item.caption || placement.caption });
    table('Figure key', item.callouts, { label: 'Mark', description: 'Meaning' });
    illustrations.delete(id);
  }

  paragraph(data.summary, 'summary');
  const details = [];
  function detail(label, value) {
    const text = Array.isArray(value) ? value.join(', ') : value;
    if (text) details.push({ label, text });
  }
  detail('Bulletin', identifiers?.bulletin_number);
  detail('Trouble codes', identifiers?.dtcs);
  detail('System', identifiers?.system_category);
  detail('Subsystems', identifiers?.subsystems);
  detail('Years', applicability?.years);
  detail('Vehicles', applicability?.makes_models);
  detail('Engines', applicability?.engines);
  detail('Transmissions', applicability?.transmissions);
  detail('Drivetrains', applicability?.drivetrains);
  detail('VIN ranges', applicability?.vin_ranges);
  detail('Exclusions', applicability?.exclusions);
  if (details.length) add('facts', { details }, 'facts');

  for (const alert of alerts) {
    const scope = alert.scope && alert.scope !== 'global' ? alert.scope : '';
    add('callout', { label: alert.severity, scope, text: alert.text }, 'alert');
  }
  table('Tightening specifications', specifications?.torque, {
    fastener: 'Fastener', value: 'Torque', sequence_or_angle: 'Sequence or angle', notes: 'Notes',
  });
  table('Electrical checks', specifications?.electrical_and_testing, {
    parameter: 'Parameter', expected_value: 'Expected reading', conditions: 'Conditions',
  });
  table('Mechanical and fluid specifications', specifications?.mechanical_and_fluids, {
    parameter: 'Parameter', value: 'Value', conditions: 'Conditions',
  });
  if (bulletin?.customer_concern) {
    heading('Reported symptom');
    paragraph(bulletin.customer_concern);
  }
  if (bulletin?.root_cause) {
    heading('Cause');
    paragraph(bulletin.root_cause);
  }
  table('Affected parts', bulletin?.affected_parts, {
    description: 'Part', old_part_number: 'Previous number', new_part_number: 'Updated number',
  });
  list('Before you start', data.prerequisites);
  table('Special tools', tools?.special_tools, { tool_id: 'Tool ID', name: 'Tool', purpose: 'Use' });
  list('Tools', tools?.standard_tools);
  list('Materials', tools?.consumables);
  list('Single-use parts', tools?.one_time_use_parts);
  for (const section of theory) {
    if (!section.points?.length) continue;
    heading(section.topic);
    for (const text of section.points) paragraph(text);
  }
  for (const connector of circuits) {
    table(connector.connector_name || 'Connector pinout', connector.pins, {
      pin: 'Pin', wire_color: 'Wire color', circuit: 'Circuit', expected_reading: 'Expected reading',
    });
  }

  for (const group of [...workflows, ...procedures]) {
    if (!group.steps.length && !group.setup && !group.decision_notes?.length) continue;
    heading(group.heading || (group.phase && group.phase[0].toUpperCase() + group.phase.slice(1)));
    paragraph(group.setup);
    for (const step of group.steps) {
      if (step.media_ref && !placements.has(step.media_ref)) return null;
      const details = [];
      function extra(label, values) {
        const items = values?.filter(value => !step.action.includes(value));
        if (items?.length) details.push({ label, text: items.join(', ') });
      }
      extra('Specifications', step.inline_specs);
      extra('Tools', step.tool_refs);
      if (step.expected_normal) details.push({ label: 'Expected', text: step.expected_normal });
      if (step.if_abnormal) details.push({ label: 'If abnormal', text: step.if_abnormal });
      add('step', { number: step.step, text: step.action, caution: step.caution, details }, 'service-step');
      illustrate(step.media_ref);
    }
    list('Decision notes', group.decision_notes);
  }
  list('After service', data.post_service_verification);
  // An unmatched drawing in the middle of a procedure must stay where
  // the author put it. Only a trailing set can safely follow the last step.
  if (illustrations.size && document.slice(-illustrations.size).some(block =>
    block.type !== 'image' || !illustrations.has(block.block_id))) return null;
  for (const id of illustrations.keys()) illustrate(id);

  // Preserve a destination only on its exact, unambiguous passage. Otherwise
  // use the original ordered reader, which can resolve links in nested cells.
  if (references.length) {
    const byText = new Map();
    for (const block of blocks) {
      if (['paragraph', 'step', 'callout'].includes(block.type))
        byText.set(block.text, byText.has(block.text) ? null : block);
    }
    for (const ref of references) {
      const target = byText.get(ref.text);
      if (!target || target.article_links) return null;
      target.article_links = ref.target_article_id
        ? [{ label: ref.text, target_article_id: ref.target_article_id }] : ref.article_links;
    }
  }
  const visible = readerBlocks(blocks, data.title);
  if (!visible.some(block => block[workshopRole] !== 'facts' && block[workshopRole] !== 'summary')) return null;
  return visible.flatMap(splitReadingBlock);
}

export function articlePresentation(article) {
  const steps = Array.isArray(article.steps) ? article.steps : [];
  const document = workshopBlocks(article.document);
  const semantic = universalBlocks(article, document);
  if (semantic) return { documentBlocks: semantic, steps: [], introBlocks: [], blocks: [], body: '', legacy: false };
  const pages = article.service_schedule ? document : diagramSheets(document, article.title);
  const visible = readerBlocks(printedBulletin(pages, article.title), article.title);
  const canonical = article.content_origin === 'canonical';
  const procedure = !article.service_schedule && (canonical ||
    document[0]?.block_id?.startsWith('full-prose:introduction:'));
  const layout = article.service_schedule ? visible : procedureLayout(visible, canonical);
  const documentBlocks = procedure ? layout.map(block => procedureBlock(block, canonical)) : layout;
  // A partly empty legacy sequence must not silently discard its missing text.
  const usable = steps.length > 0 && steps.every(step =>
    step.action?.trim() || step.heading?.trim() || step.instructions?.some(text => typeof text === 'string' && text.trim()));
  const body = String(article.body || '');
  return {
    steps: usable ? steps : [],
    documentBlocks: article.service_schedule ? serviceScheduleBlocks(documentBlocks) :
      diagramKey(documentBlocks).flatMap(splitReadingBlock),
    body,
    introBlocks: !document.length && usable ? readerBlocks(legacyIntroductionBlocks(body, steps), article.title) : [],
    blocks: document.length || usable ? [] : readerBlocks(legacyArticleBlocks(body), article.title),
    legacy: steps.length > 0 && !usable,
  };
}

export function localImageURL(value, origin, { compatibility = false, authMode = null } = {}) {
  if (typeof value !== 'string' || /[\s\u0000-\u001f]/.test(value)) return null;
  if (compatibility && /^data:image\/(png|jpeg|webp|gif);base64,[a-z\d+/=]+$/i.test(value)) return value;
  try {
    const url = new URL(value, origin);
    const paidPath = /^\/v1\/catalog\/images\/v2\.[a-zA-Z0-9_-]{1,6000}$/.test(url.pathname);
    const localToken = authMode === 'local'
      ? /^\/v1\/catalog\/images\/([a-zA-Z0-9_-]{38,6000})$/.exec(url.pathname)?.[1]
      : null;
    const localPath = localToken && localToken.length % 4 !== 1;
    return ['http:', 'https:'].includes(url.protocol) && url.origin === origin && !url.username && !url.password && !url.search && !url.hash && (compatibility || paidPath || localPath) ? url.href : null;
  } catch { return null; }
}

export function delay(ms, signal) {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const finish = () => { signal?.removeEventListener('abort', abort); resolve(); };
    const timer = setTimeout(finish, ms);
    const abort = () => { clearTimeout(timer); reject(signal.reason); };
    signal?.addEventListener('abort', abort, { once: true });
  });
}

export const DEFAULT_COLLECTION_POLL_INTERVAL_MS = 1500;
const DEFAULT_COLLECTION_POLL_WINDOW_MS = 60_000;
const DEFAULT_COLLECTION_POLL_ATTEMPTS = Math.ceil(
  DEFAULT_COLLECTION_POLL_WINDOW_MS / DEFAULT_COLLECTION_POLL_INTERVAL_MS,
);
const EMPTY_COLLECTION_PROBE_DELAY_MS = 350;
const EMPTY_COLLECTION_PROBE_TIMEOUT_MS = 500;
const FIRST_SELECTOR_CHOICES_FAST_WINDOW_MS = 22_000;
const PARTIAL_SELECTOR_FAST_WINDOW_MS = 8000;
const ENGINE_DISCOVERY_INTERVAL_MS = 4000;
const MAX_PARTIAL_SELECTOR_INTERVAL_MS = 12_000;

// Hydration polling is bounded to one minute. The UI reports source progress;
// this internal polling budget is not a user-facing attempt counter.
export async function readCollection(
  read,
  {
    signal,
    onUpdate = () => {},
    desired = '',
    attempts = DEFAULT_COLLECTION_POLL_ATTEMPTS,
    interval = DEFAULT_COLLECTION_POLL_INTERVAL_MS,
    wait = delay,
    nextEmptyRead,
    emptyProbe,
    emptyProbeDelays = [EMPTY_COLLECTION_PROBE_DELAY_MS],
    backoffWithChoices = false,
    backoffWithoutChoices = false,
    retryEmptyTransientRead = false,
    stopWithChoices = false,
    hasChoices = data => data.items.length > 0,
    now = () => performance.now(),
  } = {},
) {
  let latest;
  let fastPollingSince;
  let emptyReadRetried = false;
  let partialInterval = interval;
  let readWithWait;
  // Saved links and searches keep a fixed cadence, but share the same deadline as paged reads.
  const pollUntil = now() + DEFAULT_COLLECTION_POLL_WINDOW_MS;
  const fastWindow = stopWithChoices ? FIRST_SELECTOR_CHOICES_FAST_WINDOW_MS : PARTIAL_SELECTOR_FAST_WINDOW_MS;
  function update(data, attempt) {
    signal?.throwIfAborted();
    if (!Array.isArray(data?.items)) throw new Error('The catalog returned an unreadable list. Try again.');
    latest = data;
    onUpdate(latest, { attempt: attempt + 1, attempts });
    const usable = desired
      ? latest.items.some(item => String(item.id ?? item.year) === desired)
      : stopWithChoices && hasChoices(latest);
    return usable || !(latest.hydrating || latest.discovering) || latest.complete === true;
  }
  for (let attempt = 0; attempt < attempts; attempt++) {
    signal?.throwIfAborted();
    const remaining = Math.floor(pollUntil - now());
    if (remaining < 1 && latest) break;
    let data;
    try {
      const timeout = Math.max(1, remaining);
      if (readWithWait) {
        const started = now();
        data = await readWithWait(timeout);
        signal?.throwIfAborted();
        // If a listener stops or the request times out, continue with ordinary reads.
        if (!data || (Array.isArray(data.items) && !hasChoices(data) && data.hydrating && !data.complete))
          await wait(Math.max(0, Math.min(interval, remaining) - (now() - started)), signal);
        if (!data) {
          readWithWait = undefined;
          continue;
        }
      } else {
        data = await read(timeout);
      }
    } catch (error) {
      signal?.throwIfAborted();
      // A final request can exhaust the remaining window before returning another snapshot.
      if (latest && error instanceof CatalogRequestError && error.status === 0 && error.retryable &&
          pollUntil - now() < 1) break;
      // A failed stored read does not end an active lookup for the first choices.
      if (retryEmptyTransientRead && !emptyReadRetried && latest?.items.length === 0 &&
          latest.hydrating && error instanceof CatalogRequestError && !error.retryAfterSeconds &&
          (error.status === 503 || (error.status === 0 && error.retryable)) &&
          attempt < attempts - 1 && now() + interval < pollUntil) {
        emptyReadRetried = true;
        await wait(interval, signal);
        continue;
      }
      // Keep the usable list already shown for this request scope.
      if (latest?.items.length && error instanceof CatalogRequestError &&
          (error.status === 0 || error.status === 408 || error.status === 429 || error.status >= 500))
        return { ...latest, refreshFailed: true };
      throw error;
    }
    if (update(data, attempt)) return latest;
    if (attempt === attempts - 1 || now() >= pollUntil) break;
    readWithWait = nextEmptyRead && latest.hydrating && !hasChoices(latest) ? nextEmptyRead(latest, attempt) : undefined;
    if (readWithWait) {
      if (now() + interval >= pollUntil) break;
      continue;
    }
    if (attempt === 0 && emptyProbe && !hasChoices(latest) && emptyProbeDelays[0] < interval) {
      // Check for newly stored rows without moving the regular poll.
      const started = now();
      const deadline = Math.min(started + interval, pollUntil);
      for (const probeDelay of emptyProbeDelays) {
        if (started + probeDelay >= deadline || hasChoices(latest)) break;
        await wait(Math.max(0, started + probeDelay - now()), signal);
        const timeout = Math.min(EMPTY_COLLECTION_PROBE_TIMEOUT_MS, Math.floor(deadline - now()));
        if (timeout < 1) break;
        signal?.throwIfAborted();
        const early = await emptyProbe(timeout);
        signal?.throwIfAborted();
        if (!Array.isArray(early?.items)) break;
        const active = early.hydrating || early.discovering;
        if ((hasChoices(early) || early.complete === true || (early.discovery_instance && !active)) &&
            update(early, attempt)) return latest;
        if (!active) break;
      }
      await wait(Math.max(0, deadline - now()), signal);
    } else {
      const checkedAt = now();
      // An empty make or model picker gates the next step. Check for its
      // first rows at the normal cadence through one bounded supplier job.
      if (backoffWithChoices && ((!desired && hasChoices(latest)) || backoffWithoutChoices)) {
        fastPollingSince ??= checkedAt;
        if (!desired && latest.discovering && !latest.hydrating)
          partialInterval = Math.max(partialInterval, ENGINE_DISCOVERY_INTERVAL_MS);
        if (checkedAt - fastPollingSince >= fastWindow)
          partialInterval = Math.min(partialInterval * 2, MAX_PARTIAL_SELECTOR_INTERVAL_MS);
      } else {
        fastPollingSince = undefined;
        partialInterval = interval;
      }
      if (checkedAt + partialInterval >= pollUntil) break;
      await wait(partialInterval, signal);
    }
  }
  return { ...latest, timedOut: true };
}

export class CatalogRequestError extends Error {
  constructor(message, { status = 0, code = 'NETWORK_UNAVAILABLE', retryable = false, retryAfterSeconds = 0, requestId = '', purchaseQuote } = {}) {
    super(message); Object.assign(this, { status, code, retryable, retryAfterSeconds, requestId });
    if (purchaseQuote !== undefined) this.purchaseQuote = purchaseQuote;
  }
}
function safeRequestMessage(status) {
  if (status === 401 || status === 403) return 'Your session cannot access this catalog. Sign in or check your access.';
  if (status === 404) return 'This article or vehicle could not be found. Return to the index.';
  if (status === 410) return 'This article is no longer available.';
  if (status === 409) return 'This article is currently unavailable.';
  return 'AutoData is temporarily unavailable. Try again.';
}
const shortSourceCheckPreference = 'workshop-short-source-check';
const previewSourceCheckPreference = 'workshop-preview-source-check';
const earlySourceCheckPreference = 'workshop-early-source-check';
const shortPublicationCheckPreference = 'workshop-short-publication-check';
const finishPublishedBodyPreference = 'workshop-finish-published-body';
const publicationStatusPreference = 'workshop-publication-status';
const retainedReaderSessionPreference = 'workshop-retained-reader-session';
const retainedReaderBodyIdleMs = 250;
const sourceDocumentBodyIdleMs = 550;
export const selectedIndexSessionPreference = 'workshop-confirm-session';

export async function matchesRetainedReaderSession(response, csrf) {
  if (response?.status !== 200 || !/^[a-f0-9]{64}$/.test(response.readerSession ?? '') ||
      !csrf || !globalThis.crypto?.subtle) return false;
  try {
    const digest = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(csrf));
    return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('') === response.readerSession;
  } catch {
    return false;
  }
}

export async function retainedReaderBodyComplete(response, signal, idleMs = retainedReaderBodyIdleMs) {
  signal.throwIfAborted();
  const reader = response.clone().body.getReader();
  let complete = false;
  let stalled = false;
  let timer;
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  try {
    while (!stalled && !signal.aborted) {
      timer = setTimeout(() => {
        stalled = true;
        cancel();
      }, idleMs);
      const { done } = await reader.read();
      clearTimeout(timer);
      if (done) {
        complete = !stalled && !signal.aborted;
        break;
      }
    }
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
  } finally {
    clearTimeout(timer);
    signal.removeEventListener('abort', cancel);
    reader.releaseLock();
    if (!complete) void response.body.cancel().catch(() => {});
  }
  signal.throwIfAborted();
  return complete;
}

export async function requestArticleJSON(path, {
  signal, timeout = 10000, readableBodyTimeout = 0, fetcher = fetch, method = 'GET', body, headers = {}, cache = 'no-store',
  preferShortSourceCheck = false, preferPreviewSourceCheck = false, preferEarlySourceCheck = false,
  preferShortPublicationCheck = false,
  finishPublishedBody = false, reportBodyNetworkError = false, watchSourceBody = false, publicationCheck, retainedReaderSession = false,
  onResponseStatus, onResponseDate, onSelectedIndexSession,
} = {}) {
  const preferences = [];
  if (preferShortSourceCheck) preferences.push(shortSourceCheckPreference);
  if (preferPreviewSourceCheck && method === 'GET') preferences.push(previewSourceCheckPreference);
  if (preferEarlySourceCheck && method === 'GET') preferences.push(earlySourceCheckPreference);
  if (preferShortPublicationCheck) preferences.push(shortPublicationCheckPreference);
  if (finishPublishedBody) preferences.push(finishPublishedBodyPreference);
  if (retainedReaderSession) preferences.push(retainedReaderSessionPreference);
  if (publicationCheck) {
    preferences.push(publicationStatusPreference);
    headers = {
      ...headers,
      'X-Workshop-Publication-Job': publicationCheck.jobId,
      'X-Workshop-Source-Revision': publicationCheck.sourceRevisionId,
    };
  }
  const readTimeout = Math.max(1, Math.min(10000, timeout));
  const bodyTimeout = Math.min(10000, readableBodyTimeout);
  const earlyTimeout = bodyTimeout > readTimeout ? AbortSignal.timeout(readTimeout) : null;
  const timeoutSignal = AbortSignal.timeout(earlyTimeout ? bodyTimeout : readTimeout);
  const earlyController = earlyTimeout ? new AbortController() : null;
  const abortEarly = () => earlyController.abort(earlyTimeout.reason);
  earlyTimeout?.addEventListener('abort', abortEarly, { once: true });
  const signals = [timeoutSignal];
  if (signal) signals.push(signal);
  if (earlyController) signals.push(earlyController.signal);
  const combined = signals.length > 1 ? AbortSignal.any(signals) : timeoutSignal;
  let retryAfterSeconds = 0;
  try {
    const response = await fetcher(path, {
      method, signal: combined, credentials: 'same-origin', cache,
      ...(onSelectedIndexSession || retainedReaderSession ? { redirect: 'error' } : {}),
      headers: {
        Accept: 'application/json',
        ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...(preferences.length ? { Prefer: preferences.join(', ') } : {}),
        ...headers,
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    onResponseStatus?.(response.status, response.headers);
    const applied = response.headers.get('Preference-Applied');
    if (onSelectedIndexSession && response.status !== 401 &&
        applied?.split(',').some(preference => preference.trim() === selectedIndexSessionPreference)) {
      onSelectedIndexSession({
        exchangeCSRF: response.status === 204 ? response.headers.get('X-CSRF-Token') : null,
        expiresAt: response.headers.get('Workshop-Session-Expires'),
      });
    }
    const retry = response.headers.get('Retry-After');
    // Keep this header when a short probe times out receiving the body.
    retryAfterSeconds = retry && /^\d+$/.test(retry) ? Number(retry) : retry ? Math.max(0, Math.ceil((Date.parse(retry) - Date.now()) / 1000)) || 0 : 0;
    const confirmedPublication = applied === finishPublishedBodyPreference && retry === null;
    if (response.status === 200 && (!finishPublishedBody || confirmedPublication)) {
      earlyTimeout?.removeEventListener('abort', abortEarly);
    }
    if (watchSourceBody && response.status === 200 && applied === 'workshop-source-document' &&
        retry === null && response.body && !await retainedReaderBodyComplete(response, combined, sourceDocumentBodyIdleMs)) {
      throw new TypeError('The stored source response stopped transferring.');
    }
    let bodyError;
    const data = response.status === 204 ? null : await response.json().catch((error) => {
      bodyError = error;
      return null;
    });
    signal?.throwIfAborted();
    // The HTTP status already establishes a denial or rate limit, even if
    // the optional error details did not arrive before the body deadline.
    if (![401, 403, 404, 410, 429].includes(response.status)) combined.throwIfAborted();
    if (!response.ok) {
      const error = data?.error;
      const code = typeof error?.code === 'string' ? error.code : 'HTTP_ERROR';
      throw new CatalogRequestError(safeRequestMessage(response.status), {
        status: response.status, code, retryable: error?.retryable === true, retryAfterSeconds,
        requestId: typeof error?.request_id === 'string' ? error.request_id : '',
        purchaseQuote: response.status === 403 && code === 'ENTITLEMENT_REQUIRED' ? error.details?.purchase_quote : undefined,
      });
    }
    if (reportBodyNetworkError && retryAfterSeconds === 0 && bodyError instanceof TypeError) throw bodyError;
    if (response.status !== 204 && (!data || typeof data !== 'object' || Array.isArray(data))) {
      throw new CatalogRequestError('The catalog returned an unreadable response. Try again.', {
        code: 'INVALID_RESPONSE', retryAfterSeconds,
      });
    }
    const shortSourceCheck = preferShortSourceCheck && applied === shortSourceCheckPreference;
    const previewSourceCheck = preferPreviewSourceCheck && method === 'GET' && applied === previewSourceCheckPreference;
    const shortPublicationCheck = preferShortPublicationCheck && applied === shortPublicationCheckPreference;
    const publicationStatus = Boolean(publicationCheck && applied === publicationStatusPreference);
    const publicationCheckSupported = response.headers.get('Workshop-Publication-Check') === 'supported';
    onResponseDate?.(response.headers.get('Date'));
    return { status: response.status, data, retryAfterSeconds, shortSourceCheck, shortPublicationCheck,
      ...(retainedReaderSession ? { readerSession: response.headers.get('Workshop-Reader-Session') } : {}),
      ...(previewSourceCheck ? { previewSourceCheck } : {}),
      ...(publicationStatus ? { publicationStatus } : {}),
      ...(publicationCheckSupported ? { publicationCheckSupported } : {}),
    };
  } catch (error) {
    signal?.throwIfAborted();
    if (error instanceof CatalogRequestError) throw error;
    if (combined.aborted || error instanceof TypeError) throw new CatalogRequestError('Cannot reach AutoData. Try again.', { retryable: true, retryAfterSeconds });
    throw error;
  } finally {
    earlyTimeout?.removeEventListener('abort', abortEarly);
  }
}
const directMakePath = /^\/v1\/catalog\/years\/\d{4}\/makes\?region=US$/;
const directModelPath = /^\/v1\/catalog\/years\/\d{4}\/makes\/[a-z0-9-]+\/models\?region=US(?:&(?:stored_only|defer_refresh|optional_refresh)=1)?$/;
const directConfigurationPath = /^\/v1\/catalog\/years\/\d{4}\/makes\/[a-z0-9-]+\/models\/[a-z0-9-]+\/configurations\?region=US(?:&stored_only=1)?$/;
const directMakeTimeout = 175;
const directModelTimeout = 200;
const directConfigurationTimeout = 400;
const storedModelFallbackDelay = 100;
const storedConfigurationFallbackDelay = 150;
const directSelectorBodyTimeout = 1500;
const makeRouteKey = 'workshop:make-same-origin:';
const modelRouteKey = 'workshop:model-same-origin:';
const selectorRouteLifetime = 30000;
let directSelectorsUnavailable = false;

export function rememberSameOriginMake(path) {
  if (globalThis.location?.origin !== 'https://autodata.cars.tk' || !directMakePath.test(path)) return;
  rememberSameOriginSelector(makeRouteKey, path);
}

function rememberSameOriginSelector(key, path) {
  try {
    globalThis.sessionStorage?.setItem(key + path, String(Date.now() + selectorRouteLifetime));
  } catch {
    // The browser may restrict session storage.
  }
}

function hasRecentSameOriginSelector(key, path) {
  try {
    return Number(globalThis.sessionStorage?.getItem(key + path)) > Date.now();
  } catch {
    return false;
  }
}

function directSelectorURL(path, { method = 'GET', headers, body, preferSameOrigin }) {
  if (directSelectorsUnavailable || preferSameOrigin || method !== 'GET' || headers || body !== undefined ||
      globalThis.location?.origin !== 'https://autodata.cars.tk' ||
      typeof path !== 'string' ||
      !(directMakePath.test(path) || directModelPath.test(path) || directConfigurationPath.test(path))) return null;
  // A fast year selection on the cold page can already have cached this
  // exact list on the main origin before the catalog module was ready.
  if (directMakePath.test(path) && hasRecentSameOriginSelector(makeRouteKey, path)) return null;
  const catalog = globalThis.document?.getElementById('workshop-catalog-module');
  if (catalog?.dataset?.publicSelectors !== 'true' || !catalog.dataset.directSelectorOrigin) return null;
  return catalog.dataset.directSelectorOrigin + path;
}

async function fetchSelectorBeforeAbort(fetcher, resource, init) {
  const { signal } = init;
  signal.throwIfAborted();
  let onAbort;
  const cancelled = new Promise((_, reject) => {
    onAbort = () => reject(signal.reason);
    signal.addEventListener('abort', onAbort, { once: true });
  });
  try {
    // A browser can leave the transport promise pending after its signal is aborted.
    const response = Promise.resolve().then(() => {
      signal.throwIfAborted();
      return fetcher(resource, init);
    });
    return await Promise.race([response, cancelled]);
  } finally {
    signal.removeEventListener('abort', onAbort);
  }
}

function prepareStoredSelectorFallback(fetchSelector, resource, init, afterMs) {
  const controller = new AbortController();
  const signal = AbortSignal.any([init.signal, controller.signal]);
  const path = resource.replace(/&(?:defer_refresh|optional_refresh)=1$/, '') + '&stored_only=1';
  const prepared = { started: false, response: null, data: null, cancel: () => controller.abort() };
  prepared.pending = delay(afterMs, signal).then(async () => {
    prepared.started = true;
    const response = await fetchSelector(path, { ...init, signal, cache: 'no-store' });
    if (response.headers.has('Retry-After') || [401, 403, 429].includes(response.status)) {
      prepared.response = response;
    } else if (response.ok) {
      const data = await response.clone().json();
      signal.throwIfAborted();
      if (data?.version === 'v1' && Array.isArray(data.items) && data.items.length) {
        if (data.complete === true && !data.hydrating && !data.discovering) prepared.response = response;
        else prepared.data = data;
      }
    }
    return prepared.response;
  }).catch(() => null).finally(() => {
    if (!prepared.response) prepared.cancel();
  });
  return prepared;
}

async function readSelectorFallback(fetchSelector, resource, init, prepared, onStoredChoices) {
  if (!prepared?.started) {
    prepared?.cancel();
    return fetchSelector(resource, init);
  }
  if (prepared.response) return prepared.response;
  const regularRead = new AbortController();
  const regular = fetchSelector(resource, { ...init, signal: AbortSignal.any([init.signal, regularRead.signal]) });
  let waiting = true;
  const retained = prepared.pending.then(response => {
    if (response) return response;
    if (waiting && prepared.data && !init.signal.aborted) onStoredChoices(prepared.data);
    return regular;
  });
  try {
    const response = await Promise.race([regular, retained]);
    if (response === prepared.response) regularRead.abort();
    else prepared.cancel();
    return response;
  } catch (error) {
    prepared.cancel();
    throw error;
  } finally {
    waiting = false;
  }
}

export async function requestJSON(path, options = {}) {
  if (options.deferModelRefresh) path += '&defer_refresh=1';
  else if (options.optionalModelRefresh) path += '&optional_refresh=1';
  const direct = directSelectorURL(path, options);
  if (!direct) return (await requestArticleJSON(path, options)).data;
  const isMake = directMakePath.test(path);
  const isModel = directModelPath.test(path);
  // An embedded make list can leave the model as the first direct request.
  const connectionTimeout = isMake ? directMakeTimeout : isModel ? directModelTimeout : directConfigurationTimeout;
  const { fetcher = fetch } = options;
  const fetchSelector = (resource, init) => fetchSelectorBeforeAbort(fetcher, resource, init);
  const bodyDeadline = performance.now() + Math.max(1, Math.min(10000, options.timeout ?? 10000));
  let timeout = options.timeout;
  let sameOriginModelError;
  // A quick revisit can use the route that just returned model choices.
  if (isModel && hasRecentSameOriginSelector(modelRouteKey, path)) {
    let explicitRetryAfter = false;
    try {
      const { data } = await requestArticleJSON(path, {
        ...options,
        async fetcher(resource, init) {
          const response = await fetchSelector(resource, init);
          explicitRetryAfter = response.headers.has('Retry-After');
          return response;
        },
      });
      return data;
    } catch (error) {
      options.signal?.throwIfAborted();
      const remaining = Math.floor(bodyDeadline - performance.now());
      const transient = error instanceof CatalogRequestError && !explicitRetryAfter && !error.retryAfterSeconds &&
        ([502, 503, 504].includes(error.status) || (!error.status && (error.retryable || error.code === 'INVALID_RESPONSE')));
      if (!transient || remaining < 1) throw error;
      sameOriginModelError = error;
      timeout = remaining;
      try {
        globalThis.sessionStorage?.removeItem(modelRouteKey + path);
      } catch {
        // The browser may restrict session storage.
      }
    }
  }
  const connection = new AbortController();
  let rememberModelFallback = false;
  let canRetryDirectBody = false;
  let bodyTimer;
  const read = requestArticleJSON(path, {
    ...options,
    timeout,
    reportBodyNetworkError: true,
    async fetcher(resource, init) {
      init.signal.throwIfAborted();
      const deadline = setTimeout(() => connection.abort(), connectionTimeout);
      // The read-only probe can prepare an exact retained list while the
      // direct request is waiting for headers. Only a transport failure or
      // transient gateway error makes the prepared list eligible.
      const prepared = options.onStoredChoices && !sameOriginModelError && !isMake && !path.endsWith('&stored_only=1')
        ? prepareStoredSelectorFallback(fetchSelector, resource, init,
            isModel ? storedModelFallbackDelay : storedConfigurationFallbackDelay)
        : null;
      let response;
      try {
        response = await fetchSelector(direct, {
          ...init,
          signal: AbortSignal.any([init.signal, connection.signal]),
          credentials: 'omit',
          redirect: 'error',
          referrerPolicy: 'no-referrer',
        });
      } catch {
        init.signal.throwIfAborted();
        // The first lookup can outrun the connection hint. A short make timeout
        // still lets subsequent selectors use a connection that has since warmed.
        if (!isMake || !connection.signal.aborted) directSelectorsUnavailable = true;
      } finally {
        clearTimeout(deadline);
      }
      // The main origin can still serve recorded choices during an edge outage.
      // Preserve any explicit wait from the direct selector.
      if (response && (![502, 503, 504].includes(response.status) || response.headers.has('Retry-After'))) {
        prepared?.cancel();
        canRetryDirectBody = response.ok && !response.headers.has('Retry-After');
        if (canRetryDirectBody) {
          // Keep part of the overall budget available if the direct body stalls.
          bodyTimer = setTimeout(() => connection.abort(), directSelectorBodyTimeout);
        }
        return response;
      }
      init.signal.throwIfAborted();
      if (response?.body) void response.body.cancel().catch(() => {});
      if (sameOriginModelError) throw sameOriginModelError;
      const fallback = await readSelectorFallback(fetchSelector, resource, init, prepared, options.onStoredChoices);
      if (isMake && fallback.ok) rememberSameOriginMake(path);
      rememberModelFallback = isModel && connection.signal.aborted && fallback.ok;
      return fallback;
    },
  }).finally(() => clearTimeout(bodyTimer));
  try {
    const { data } = await read;
    if (rememberModelFallback && Array.isArray(data?.items) && data.items.length)
      rememberSameOriginSelector(modelRouteKey, path);
    return data;
  } catch (error) {
    options.signal?.throwIfAborted();
    const remaining = Math.floor(bodyDeadline - performance.now());
    // A stalled or truncated direct body can surface as a network error or invalid JSON.
    if (sameOriginModelError || !canRetryDirectBody || !(error instanceof CatalogRequestError) ||
        error.status || !(error.retryable || error.code === 'INVALID_RESPONSE') || remaining < 1) throw error;
    const fallback = await requestArticleJSON(path, { ...options, timeout: remaining, fetcher: fetchSelector });
    if (isMake) rememberSameOriginMake(path);
    return fallback.data;
  }
}

// Some catalogs list SUVs under a separate truck make and split a model
// into body and drive variants. Resolve only named children of the chosen model.
function alternateMakes(make) {
  if (make.endsWith('-truck')) return [];
  if (make === 'chevrolet') return ['chevy-truck'];
  if (make === 'dodge' || make === 'ram') return ['dodge-or-ram-truck'];
  if (make === 'nissan') return ['nissan-datsun', 'nissan-datsun-truck'];
  return [make + '-truck'];
}

function modelVariant(parent, child) {
  if (child === parent) return true;
  // Offer separately labelled drive choices for broad two- and four-wheel
  // categories. Selection always uses the specific model's own ID.
  if (parent.endsWith('-2wd')) return ['rwd', 'fwd'].some(drive => child === parent.slice(0, -3) + drive);
  if (parent.endsWith('-4wd')) return child === parent.slice(0, -3) + 'awd';
  if (!child.startsWith(parent + '-')) return false;
  const suffix = child.slice(parent.length + 1);
  const body = suffix.replace(/(?:^|-)(?:awd|fwd|rwd|2wd|4wd|4x2|4x4)$/, '');
  return !body || /^(?:sedan|coupe|wagon|convertible|hatchback|sportback|tourx|gs)$/.test(body);
}

// For US 2022 Defenders the service catalog calls both V8 trims P525.
// The 90 and 110 have separate repair coverage.
function defenderV8Variant({ year, make, model }) {
  if (year !== '2022' || make !== 'land-rover') return null;
  const match = /^(defender-(?:90|110))-v8(-carpathian-edition)?$/.exec(model);
  if (!match) return null;
  return { model: match[1] + '-p525-l663', trim: match[2] ? 'Carpathian Edition' : '' };
}

// The two US 2016 body generations share a 1.4 L displacement, but use
// different engines. VIN character four distinguishes their service manuals.
function cruzeVinVariant({ year, make, model }) {
  if (year !== '2016' || make !== 'chevrolet') return null;
  if (model === 'cruze-gen-ii-vin-b') return { model: 'cruze', engines: ['1.4'] };
  if (model === 'cruze-vin-p') return { model: 'cruze-limited', engines: ['1.4', '1.8'] };
  return null;
}

// US trim names and service manuals can be indexed under different models.
// Keep each verified body or drive selectable and resolve its live ID independently.
const trimServices = new Map([
  ['1995/toyota/camry-le', {
    make: 'toyota', models: {
      'Camry Coupe 2-Door': ['2.2', '3.0'], 'Camry Sedan 4-Door': ['2.2', '3.0'], 'Camry Wagon': ['2.2', '3.0'],
    },
  }],
  ['2004/hyundai/elantra-gt', { make: 'hyundai', models: { Elantra: ['2.0'] } }],
  ['2007/honda/odyssey-ex-l', { make: 'honda-truck', models: { Odyssey: ['3.5'] } }],
  ['2010/honda/cr-v-ex-l', { make: 'honda-truck', models: { 'CR-V 2WD': ['2.4'], 'CR-V 4WD': ['2.4'] } }],
  ['2011/toyota/prius-base', { make: 'toyota', models: { Prius: ['1.8'] } }],
  ['2015/mazda/cx-5-touring', { make: 'mazda-truck', models: { 'CX-5 AWD': ['2.5'], 'CX-5 FWD': ['2.5'] } }],
  ['2018/fiat/500-ff', { make: 'fiat', models: { '500': ['1.4'] }, fallbackOnly: true }],
  // For the 2018 US Grand Cherokee, the 5.7 L is certified with 4WD only.
  ['2018/jeep/grand-cherokee-wk', {
    make: 'jeep-truck', models: {
      'Grand Cherokee 2WD': ['3.0', '3.6'],
      'Grand Cherokee 4WD': ['3.0', '3.6', '5.7', '6.2', '6.4'],
    },
  }],
  ['2018/subaru/outback-2-5i-limited', { make: 'subaru', models: { Outback: ['2.5'] } }],
  // US 2021 430i Base covers two rear-drive bodies. Only the coupe offered xDrive.
  ['2021/bmw/430i-base', {
    make: 'bmw', models: { '430i Coupe (G22)': ['2.0'], '430i Convertible (G23)': ['2.0'] },
  }],
  ['2021/bmw/430i-xdrive-base', { make: 'bmw', models: { '430i xDrive Coupe (G22)': ['2.0'] } }],
]);

function selectorSlug(value) {
  return String(value || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
}

export async function loadModelVariants(selection, {
  makes, models, refreshModels, signal, onChoices, storedOnly = false, directAvailable = false, request = requestJSON,
}) {
  const { year, make, model } = selection;
  if (storedOnly && /-(?:awd|fwd|rwd|2wd|4wd|4x2|4x4)$/.test(model)) return;
  const defender = defenderV8Variant(selection);
  const cruze = cruzeVinVariant(selection);
  const trim = trimServices.get(year + '/' + make + '/' + model);
  if (trim?.fallbackOnly && directAvailable) return;
  const serviceModel = defender?.model ?? cruze?.model;
  const serviceModels = trim ? Object.keys(trim.models) : serviceModel ? [serviceModel] : null;
  const serviceMake = trim?.make ?? make;
  const related = (serviceModels ? [serviceMake] : alternateMakes(make))
    .filter(id => id !== make && makes.some(item => item.id === id));
  const lookups = new Map();
  const choices = new Set();
  const deadline = AbortSignal.any([signal, AbortSignal.timeout(8000)]);

  // A supplier can leave a scope incomplete even when its peer already
  // supplied the requested model or engine. Schedule only genuine misses.
  async function read(name, target, update) {
    const path = vehicleSelectorPath(name, target);
    const options = { signal: deadline };
    const saved = await requestStoredSelector(path, options, request);
    deadline.throwIfAborted();
    if (storedOnly || saved.complete) {
      update(saved.items);
      return;
    }
    const active = saved.hydrating || saved.discovering;
    if (!active && update(saved.items)) return;
    let first = true;
    await readCollection(() => {
      if (!first) return requestStoredSelector(path, options, request);
      first = false;
      return active ? saved : request(path, options);
    }, {
      signal: deadline, interval: 400, attempts: 16,
      onUpdate: data => update(data.items),
    });
  }
  function queueModels(makeId, items) {
    if (deadline.aborted) return;
    let matched = false;
    for (const item of items) {
      const serviceLabel = serviceModels?.find(label => selectorSlug(label) === item.id);
      const matches = serviceModels ? makeId === serviceMake && serviceLabel : modelVariant(model, item.id);
      if (!matches || (makeId === make && item.id === model)) continue;
      matched = true;
      const key = makeId + '/' + item.id;
      if (lookups.has(key) || lookups.size >= 6) continue;
      const target = { year, make: makeId, model: item.id };
      const engines = trim?.models[serviceLabel] ?? cruze?.engines;
      const lookup = read('configuration', target, configurations => {
        const added = [];
        for (const row of configurations) {
          if (!row.id || choices.has(row.id) || row.region !== 'US' || String(row.year) !== year ||
              selectorSlug(row.make) !== makeId || selectorSlug(row.model) !== item.id ||
              !row.complete || row.configuration_unresolved || row.engine_variant_market_unverified ||
              !(row.engine || row.engine_variant || row.trim || row.drivetrain)) continue;
          if (engines && !engines.includes(String(row.engine).replace(/\s*L$/i, ''))) continue;
          // These trim mappings cover the engine-only service entries. More
          // specific configurations require independent fitment evidence.
          if (trim && (row.market_unverified || row.engine_variant || row.trim || row.drivetrain || row.body_style)) continue;
          const choice = { ...row, selector: target };
          if (trim) choice.model = serviceLabel;
          if (trim?.fallbackOnly) choice.serviceFallback = true;
          if (defender) {
            if (!/^5\.0(?:\s*L)?$/i.test(row.engine) || (row.engine_variant && row.engine_variant !== 'V8')) continue;
            choice.variantLabel = configurationLabel({ ...row, engine_variant: 'V8', trim: defender.trim || row.trim });
          }
          choices.add(row.id);
          added.push(choice);
        }
        if (added.length) onChoices(added);
        return added.length > 0;
      });
      // An unavailable sibling must not cancel the other exact lookups.
      lookups.set(key, lookup.catch(() => null));
    }
    return matched;
  }

  queueModels(make, models);
  // A partial parent picker can add more models in the background.
  if (!storedOnly) refreshModels?.(items => queueModels(make, items));
  await Promise.all(lookups.values());
  if (choices.size || deadline.aborted) return;
  await Promise.allSettled(related.map(makeId =>
    read('model', { year, make: makeId }, items => queueModels(makeId, items))));
  await Promise.all(lookups.values());
}

export function vehicleSelectorPath(name, selection) {
  const year = encodeURIComponent(selection.year ?? '');
  const make = encodeURIComponent(selection.make ?? '');
  const model = encodeURIComponent(selection.model ?? '');
  return {
    year: '/v1/catalog/years',
    make: `/v1/catalog/years/${year}/makes?region=US`,
    model: `/v1/catalog/years/${year}/makes/${make}/models?region=US`,
    configuration: `/v1/catalog/years/${year}/makes/${make}/models/${model}/configurations?region=US`,
  }[name];
}

export function requestStoredSelector(path, options, request = requestJSON) {
  const separator = path.includes('?') ? '&' : '?';
  return request(`${path}${separator}stored_only=1`, options);
}

export function startSavedSelectorReads(params, request = requestJSON) {
  const year = params.get('year') || '';
  // These routes can open without the vehicle hierarchy, or depend on the session.
  if (params.get('sample') === '1' || params.get('demo') === '1' ||
      params.has('order') || params.get('view') === 'library' || params.has('article') ||
      (params.has('configuration') && params.get('q')?.trim()) ||
      !/^\d{4}$/.test(year) || Number(year) < 1886 || Number(year) > 2100) return null;
  const controller = new AbortController();
  const selection = { year, make: params.get('make'), model: params.get('model') };
  const reads = {};
  for (const name of ['year', 'make', 'model', 'configuration']) {
    const path = vehicleSelectorPath(name, selection);
    // Years can continue loading while a selection changes below the year picker.
    reads[name] = (name === 'year' ? request(path) : requestStoredSelector(path, { signal: controller.signal }, request))
      .catch(() => null);
    const value = selection[name];
    if (!value || value.length > 128 || value === '.' || value === '..') break;
  }
  return { route: params.toString(), reads, abort: () => controller.abort() };
}

export function requestInitialYears(params, request = requestJSON) {
  if (params.has('configuration') || params.has('order') || params.get('view') === 'library') return null;
  return request('/v1/catalog/years').catch(() => null);
}
