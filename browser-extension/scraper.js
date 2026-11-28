function scrapeVisibleProduct(pageUrl = window.location.href) {
  let hostname;
  try {
    hostname = new URL(pageUrl).hostname.toLowerCase().replace(/^www\./, "");
  } catch {
    return {error: "Could not read the current product page URL."};
  }
  const isMeesho = hostname === "meesho.com" || hostname.endsWith(".meesho.com");
  const isMyntra = hostname === "myntra.com" || hostname.endsWith(".myntra.com");
  if (!isMeesho && !isMyntra) {
    return {error: "Open a Meesho or Myntra product page before capturing."};
  }

  const pageText = document.body?.innerText || "";
  if (/\b(access denied|robot check|captcha|verify you are human|unusual traffic)\b/i.test(
    `${document.title}\n${pageText.slice(0, 2500)}`,
  )) {
    return {error: "The store is showing an access challenge. No product data was captured."};
  }

  const main = document.querySelector("main") || document.body;
  const meta = selector => document.querySelector(selector)?.getAttribute("content")?.trim() || "";
  const productTitle = value => {
    const cleaned = (value || "").replace(/\s+/g, " ").trim();
    return cleaned && !/^(meesho|myntra|access denied)$/i.test(cleaned) ? cleaned : "";
  };
  const title = [
    meta('meta[property="og:title"]'),
    meta('meta[name="twitter:title"]'),
    main.querySelector("h1")?.innerText,
    document.title,
  ].map(productTitle).find(Boolean);
  if (!title) return {error: "Could not find a product title on this page."};

  const findProduct = value => {
    if (Array.isArray(value)) {
      for (const item of value) {
        const found = findProduct(item);
        if (found) return found;
      }
    } else if (value && typeof value === "object") {
      const types = Array.isArray(value["@type"]) ? value["@type"] : [value["@type"]];
      if (types.some(type => String(type || "").toLowerCase().endsWith("product"))) return value;
      for (const item of Object.values(value)) {
        const found = findProduct(item);
        if (found) return found;
      }
    }
    return null;
  };
  let structuredProduct = null;
  for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      structuredProduct = findProduct(JSON.parse(script.textContent || ""));
    } catch {
      continue;
    }
    if (structuredProduct) break;
  }

  const parsePrice = (value, allowBareNumber = false) => {
    const text = String(value || "").replace(/\u00a0/g, " ").trim();
    const match = text.match(/(?:₹\s*|INR\s*|Rs\.?\s*)([\d,]+(?:\.\d{1,2})?)/i);
    const bare = allowBareNumber && /^\d[\d,]*(?:\.\d{1,2})?$/.test(text)
      ? text.replace(/,/g, "")
      : null;
    const parsed = Number((match?.[1] || bare || "").replace(/,/g, ""));
    return Number.isFinite(parsed) && parsed > 0 ? parsed.toFixed(2) : null;
  };
  let price = null;
  for (const node of main.querySelectorAll('[itemprop="price"], [data-testid*="price" i], [class*="price" i], h2, h3, h4, h5, [role="heading"]')) {
    const style = window.getComputedStyle(node);
    if (style.display === "none" || style.visibility === "hidden" || node.getClientRects().length === 0) continue;
    const text = node.getAttribute("content") || node.innerText || "";
    price = parsePrice(text, node.matches('[itemprop="price"]'));
    if (price) break;
  }
  if (!price) {
    price = parsePrice(meta('meta[property="product:price:amount"]') || meta('meta[property="og:price:amount"]'), true);
  }
  if (!price && structuredProduct) {
    const offers = Array.isArray(structuredProduct.offers)
      ? structuredProduct.offers
      : [structuredProduct.offers];
    for (const offer of offers) {
      price = parsePrice(offer?.price ?? offer?.lowPrice, true);
      if (price) break;
    }
  }
  if (!price) return {error: "Could not find a visible current price. No product data was captured."};

  const specifications = {};
  const addSpecification = (key, value) => {
    const name = String(key || "").trim();
    const detail = typeof value === "object" && value !== null
      ? value.name || value.value || ""
      : value;
    const text = String(detail || "").replace(/\s+/g, " ").trim();
    if (name && text && name.length <= 50 && text.length <= 120 && Object.keys(specifications).length < 20) {
      specifications[name] = text;
    }
  };
  const properties = structuredProduct?.additionalProperty;
  for (const property of Array.isArray(properties) ? properties : properties ? [properties] : []) {
    if (property && typeof property === "object") addSpecification(property.name, property.value);
  }
  for (const key of ["color", "size", "material", "weight", "width", "height", "depth"]) {
    if (structuredProduct?.[key] != null) addSpecification(key, structuredProduct[key]);
  }

  const knownLabels = new Map([
    ["brand", "Brand"], ["model", "Model"], ["color", "Color"], ["size", "Size"],
    ["fabric", "Fabric"], ["material", "Material"], ["ram", "RAM"],
    ["storage", "Storage"], ["memory", "Memory"], ["capacity", "Capacity"],
    ["display", "Display"], ["processor", "Processor"], ["fit/shape", "Fit/Shape"],
    ["length", "Length"], ["weight", "Weight"],
  ]);
  const lines = (main.innerText || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  for (let index = 0; index < lines.length; index += 1) {
    const inline = lines[index].match(/^([^:：]{1,30})[:：]\s*(.{1,120})$/);
    const label = (inline?.[1] || lines[index]).toLowerCase();
    const key = knownLabels.get(label);
    if (!key || specifications[key]) continue;
    const value = inline?.[2] || lines[index + 1];
    if (value && !knownLabels.has(value.toLowerCase())) addSpecification(key, value);
  }

  const brandValue = typeof structuredProduct?.brand === "object"
    ? structuredProduct.brand.name
    : structuredProduct?.brand;
  const image = Array.isArray(structuredProduct?.image)
    ? structuredProduct.image[0]
    : typeof structuredProduct?.image === "object"
      ? structuredProduct.image.url || structuredProduct.image.contentUrl
      : structuredProduct?.image;
  const imageUrl = image || meta('meta[property="og:image"]') || meta('meta[name="twitter:image"]');
  return {
    url: pageUrl,
    title: title.slice(0, 500),
    price,
    currency: "INR",
    brand: brandValue ? String(brandValue).slice(0, 200) : specifications.Brand || null,
    model: structuredProduct?.model ? String(structuredProduct.model).slice(0, 200) : specifications.Model || null,
    category: structuredProduct?.category ? String(structuredProduct.category).slice(0, 100) : null,
    specifications,
    image_url: /^https?:\/\//i.test(imageUrl || "") ? imageUrl : null,
  };
}
