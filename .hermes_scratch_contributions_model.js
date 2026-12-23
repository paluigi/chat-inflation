// Pure logic for the HICP contributions page: the aggregate hierarchy, the
// sub-component selection rules and the contribution formulas. The formulas are
// the additive "Ribe" decomposition used by Eurostat (HICP Methodological
// Manual, section 8.6.3) and implemented in the `hicp` R package.
//
// Nothing here touches the DOM or DuckDB, so the module can be exercised
// directly in Node.

// Published weights are rounded to 0.01 per mille, so the weights of `count`
// sub-components add up to their aggregate's only within this margin (per
// mille of the total). A wider gap means that part of the aggregate is not in
// the sub-components.
const roundingMargin = (count) => 0.005 * (count + 1);

const NO_PARENT = new Set([undefined, null, '', 'NA', 'NULL', 'null']);

const yearOf = (month) => Number(month.slice(0, 4));

const weight = (weights, code, year) => {
    const value = weights.get(code)?.get(year);
    return Number.isFinite(value) && value > 0 ? value : 0;
};

const level = (idx, code, month) => {
    const value = idx.get(code)?.get(month);
    return Number.isFinite(value) && value > 0 ? value : undefined;
};

// 'YYYY-MM' shifted by `offset` months
export function shiftMonth(month, offset) {
    const total = yearOf(month) * 12 + Number(month.slice(5, 7)) - 1 + offset;
    return `${Math.floor(total / 12)}-${String((total % 12) + 1).padStart(2, '0')}`;
}

// True when every element of `small` is also in `big`. An empty set stands for
// "composition unknown" and never matches.
export function isSubset(small, big) {
    if (small === undefined || big === undefined || small.size === 0 || small.size > big.size) return false;
    for (const element of small) {
        if (!big.has(element)) return false;
    }
    return true;
}

/**
 * Build the hierarchy used to list and validate sub-components.
 *
 * `coicopRows` are the rows of coicop18.csv (code, name, parent); `saRows` are
 * the rows of special_aggregates.csv (aggregate, code).
 */
export function buildHierarchy(coicopRows, saRows = []) {
    const names = new Map();
    const order = new Map();
    const children = new Map();      // COICOP code -> child codes
    const components = new Map();    // special aggregate -> COICOP codes it is made of
    const special = new Set();

    coicopRows.forEach((row, index) => {
        names.set(row.code, row.name);
        order.set(row.code, index);
        if (!NO_PARENT.has(row.parent)) {
            if (!children.has(row.parent)) children.set(row.parent, []);
            children.get(row.parent).push(row.code);
        }
    });

    saRows.forEach(row => {
        special.add(row.aggregate);
        // Components missing from the COICOP map cannot be placed in the tree
        if (!names.has(row.code)) return;
        if (!components.has(row.aggregate)) components.set(row.aggregate, []);
        components.get(row.aggregate).push(row.code);
    });

    // The leaf set of a node is the set of childless COICOP codes it contains.
    // Two nodes overlap exactly when their leaf sets intersect, whichever kind
    // of node they are, so one rule covers COICOP items and special aggregates.
    const leaves = new Map();
    const leafSet = (code) => {
        if (leaves.has(code)) return leaves.get(code);
        const set = new Set();
        leaves.set(code, set);
        const kids = children.get(code);
        if (!kids) set.add(code);
        else kids.forEach(kid => leafSet(kid).forEach(leaf => set.add(leaf)));
        return set;
    };
    for (const code of names.keys()) leafSet(code);
    special.forEach(aggregate => {
        const set = new Set();
        (components.get(aggregate) || []).forEach(code => leaves.get(code).forEach(leaf => set.add(leaf)));
        leaves.set(aggregate, set);
    });

    return { names, order, children, components, special, leaves };
}

// Direct sub-components of a node: the COICOP children of an item, or the
// codes a special aggregate is made of.
export function directChildren(hierarchy, code) {
    const kids = hierarchy.special.has(code) ? hierarchy.components.get(code) : hierarchy.children.get(code);
    return kids || [];
}

/**
 * Every node that lies inside `top` (COICOP descendants and nested special
 * aggregates alike), nearest first and in map order.
 */
export function candidates(hierarchy, top) {
    const topLeaves = hierarchy.leaves.get(top);
    const distance = distanceFromTop(hierarchy, top);
    const found = [];
    for (const [code, set] of hierarchy.leaves) {
        if (code !== top && isSubset(set, topLeaves)) found.push(code);
    }
    const far = (code) => distance.has(code) ? distance.get(code) : Infinity;
    return found.sort((a, b) => far(a) - far(b) || hierarchy.order.get(a) - hierarchy.order.get(b));
}

function distanceFromTop(hierarchy, top) {
    const distance = new Map([[top, 0]]);
    const queue = [top];
    while (queue.length > 0) {
        const code = queue.shift();
        directChildren(hierarchy, code).forEach(kid => {
            if (!distance.has(kid)) {
                distance.set(kid, distance.get(code) + 1);
                queue.push(kid);
            }
        });
    }
    // Special aggregates lying inside the top without being listed among its
    // codes are still natural sub-components: just below the top when the top is
    // itself a special aggregate, just below the direct children otherwise.
    const nested = hierarchy.special.has(top) ? 0.5 : 1.5;
    hierarchy.special.forEach(code => {
        if (!distance.has(code)) distance.set(code, nested);
    });
    return distance;
}

// True when the two non-empty sets share at least one element
export function overlaps(a, b) {
    const [small, big] = a.size <= b.size ? [a, b] : [b, a];
    for (const element of small) {
        if (big.has(element)) return true;
    }
    return false;
}

/**
 * Nodes that cannot be added to a selection because they overlap one of the
 * `selected` nodes. For COICOP items these are their ancestors and
 * descendants; a special aggregate overlaps whenever it shares a leaf with the
 * selection, even when it only cuts across part of an item.
 */
export function blockedBy(hierarchy, selected) {
    const blocked = new Set();
    const picked = selected.map(code => hierarchy.leaves.get(code)).filter(set => set !== undefined && set.size > 0);
    for (const [code, set] of hierarchy.leaves) {
        if (set.size === 0) continue;
        if (picked.some(other => overlaps(set, other))) blocked.add(code);
    }
    return blocked;
}

// True when two of the `selected` nodes overlap, i.e. would be counted twice
export function hasOverlap(hierarchy, selected) {
    const sets = selected.map(code => hierarchy.leaves.get(code)).filter(set => set !== undefined && set.size > 0);
    for (let i = 0; i < sets.length; i++) {
        for (let j = i + 1; j < sets.length; j++) {
            if (overlaps(sets[i], sets[j])) return true;
        }
    }
    return false;
}

// True when the weights of `codes` add up to the weight of `top` in a year,
// as far as the rounding of published weights allows
function carryWholeWeight(weights, top, codes, year) {
    const parentWeight = weight(weights, top, year);
    const published = codes.map(code => weight(weights, code, year)).filter(value => value > 0);
    const sum = published.reduce((total, value) => total + value, 0);
    return parentWeight > 0 && published.length > 0
        && Math.abs(parentWeight - sum) <= roundingMargin(published.length);
}

// Per year: the top aggregate's weight, the sum of its direct children's
// weights and the scale that reconciles the two when they only differ by rounding.
export function weightFactors(weights, top, kids, years) {
    const factors = new Map();
    for (const year of years) {
        const parentWeight = weight(weights, top, year);
        const published = kids.map(code => weight(weights, code, year)).filter(value => value > 0);
        const childrenSum = published.reduce((total, value) => total + value, 0);
        const roundable = childrenSum > 0 && parentWeight > 0
            && Math.abs(parentWeight - childrenSum) <= roundingMargin(published.length);
        factors.set(year, { parentWeight, childrenSum, scale: roundable ? parentWeight / childrenSum : 1 });
    }
    return factors;
}

/**
 * Contributions of each selected sub-component to the top aggregate's rate of
 * change, in percentage points, for every month in `months` (ascending).
 *
 * `idx` and `weights` are nested Maps: code -> month ('YYYY-MM') / year ->
 * value. `metric` is 'yoy' or 'mom'. A contribution the published data cannot
 * support is `null`.
 */
export function computeContributions({ idx, weights, top, selected, children, metric, months }) {
    const years = new Set();
    months.forEach(month => {
        years.add(yearOf(month));
        years.add(yearOf(month) - 1);
    });
    const factors = weightFactors(weights, top, children, [...years].sort());

    // A wrong name here would not fail on its own, it would just yield the
    // other kind of contribution
    if (metric !== 'yoy' && metric !== 'mom') throw new Error(`Unknown metric: ${metric}`);
    const defined = (...values) => values.every(value => value !== undefined);

    // A term is zero when its weight is zero whatever the indices do; with a
    // positive weight it needs the index levels, and is undefined when they are
    // not published.
    const term = (share, ...rest) => {
        if (share === 0 || rest.some(value => value === 0)) return 0;
        return defined(share, ...rest) ? rest.reduce((product, value) => product * value, share) : undefined;
    };

    // Weight of a sub-component as a share of the top aggregate's weight
    const share = (code, year) => {
        const { parentWeight, scale } = factors.get(year);
        const w = weight(weights, code, year);
        return w === 0 ? 0 : parentWeight > 0 ? (scale * w) / parentWeight : undefined;
    };

    // The share of a basket revalued at the prices of `month`. The weights of a
    // year serve the twelve months of that year and refer to the previous
    // December, their price reference period. In December the following year's
    // weights already apply, and they are not revalued (HICP Methodological
    // Manual, section 8.6.2, footnote 222)
    const priceUpdatedShare = (code, month) => {
        const december = month.endsWith('-12');
        const current = share(code, december ? yearOf(month) + 1 : yearOf(month));
        if (current !== undefined && current !== 0) {
            const reference = december ? month : `${yearOf(month) - 1}-12`;
            const item = level(idx, code, month);
            const itemRef = level(idx, code, reference);
            const aggregate = level(idx, top, month);
            const aggregateRef = level(idx, top, reference);
            if (defined(item, itemRef, aggregate, aggregateRef)) return current * (item / itemRef) / (aggregate / aggregateRef);
            return undefined;
        }
        return current;
    };

    const change = (code, from, to) => {
        const a = level(idx, code, from);
        const b = level(idx, code, to);
        return defined(a, b) ? b / a - 1 : undefined;
    };

    // Ratio of two index levels of the top aggregate
    const ratio = (from, to) => {
        const a = level(idx, top, from);
        const b = level(idx, top, to);
        return defined(a, b) ? b / a : undefined;
    };

    const contributions = new Map();
    const missing = new Map();

    selected.forEach(code => {
        const series = [];
        let gaps = 0;
        months.forEach(month => {
            let value;
            if (metric === 'mom') {
                const previous = shiftMonth(month, -1);
                value = term(priceUpdatedShare(code, previous), change(code, previous, month));
            } else {
                const link = `${yearOf(month) - 1}-12`;   // December of the previous year
                const yearAgo = shiftMonth(month, -12);
                const thisYear = term(share(code, yearOf(month)), ratio(yearAgo, link), change(code, link, month));
                const lastYear = term(priceUpdatedShare(code, yearAgo), change(code, yearAgo, link));
                value = defined(thisYear, lastYear) ? thisYear + lastYear : undefined;
            }
            if (value === undefined) {
                gaps++;
                value = null;
            } else {
                value = 100 * value;
            }
            series.push(value);
        });
        contributions.set(code, series);
        missing.set(code, gaps);
    });

    return { months, contributions, missing, factors };
}

/**
 * Line the contributions up with the top aggregate's published rate.
 *
 * Where the selected sub-components carry the whole weight of the aggregate,
 * whatever separates their contributions from the published rate is noise (the
 * rate is published with one decimal) and is spread over them in proportion to
 * their weights, so that nothing is left to "Others". Where they do not, part
 * of the aggregate is outside the selection, and its share of the rate is
 * returned as "Others".
 *
 * Returns the contributions per code (adjusted where they carry the whole
 * weight), "Others" per month (0 where nothing is left, `null` where the rate
 * or a contribution is unknown), whether the weights add up in each year and
 * the largest adjustment made.
 */
export function reconcile({ rates, weights, top, selected, months, contributions }) {
    const complete = new Map();
    months.forEach(month => {
        const year = yearOf(month);
        if (!complete.has(year)) complete.set(year, carryWholeWeight(weights, top, selected, year));
    });

    const closed = new Map(selected.map(code => [code, [...contributions.get(code)]]));
    let largestAdjustment = 0;
    const others = months.map((month, index) => {
        const rate = rates.get(top)?.get(month);
        const values = selected.map(code => contributions.get(code)[index]);
        if (!Number.isFinite(rate) || values.some(value => value === null)) return null;
        const gap = rate - values.reduce((sum, value) => sum + value, 0);
        if (!complete.get(yearOf(month))) return gap;

        const published = selected.map(code => weight(weights, code, yearOf(month)));
        const total = published.reduce((sum, value) => sum + value, 0);
        selected.forEach((code, position) => {
            closed.get(code)[index] += gap * published[position] / total;
        });
        largestAdjustment = Math.max(largestAdjustment, Math.abs(gap));
        return 0;
    });

    return { contributions: closed, others, complete, largestAdjustment };
}

// Share of the top aggregate's published weight held by `codes` in a year
export function weightShare(weights, top, codes, year) {
    const parentWeight = weight(weights, top, year);
    if (parentWeight === 0) return null;
    return codes.reduce((sum, code) => sum + weight(weights, code, year), 0) / parentWeight;
}
