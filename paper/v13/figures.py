"""Regenerate the analytical figures from the replication results.

All data dependencies are relative to this directory. The two parcel-level
maps are available in the paper. No imagery or point locations are required.
"""
import json
from pathlib import Path

import matplotlib as mpl
mpl.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import patheffects as pe
from matplotlib.colors import LinearSegmentedColormap, Normalize
from matplotlib.patches import Patch, Rectangle
from matplotlib.collections import PatchCollection
from matplotlib.ticker import MaxNLocator, StrMethodFormatter
import pandas as pd
import numpy as np
from pyproj import Transformer
import shapely as sh
from shapely.plotting import patch_from_polygon

INK, MUTED, LINE = "#172f3a", "#445966", "#c7d0d5"
BLUE, TEAL, RUST = "#204e70", "#076e64", "#9e5024"
WASH = "#eef3f5"

mpl.rcParams.update({
    "font.size": 10, "font.family": "DejaVu Sans", "text.color": INK,
    "axes.labelcolor": INK, "axes.titlecolor": INK, "axes.titleweight": "bold",
    "xtick.color": INK, "ytick.color": INK, "axes.edgecolor": MUTED,
    "axes.linewidth": .7, "axes.spines.right": False, "axes.spines.top": False,
    "legend.frameon": False, "hatch.linewidth": .6, "savefig.facecolor": "white",
    "text.parse_math": False, "axes.axisbelow": True,
})

DATA = Path(__file__).resolve().parent / "data"
OUTPUT = DATA.parent / "results" / "figures"


def require(value, message):
    if not value:
        raise ValueError(message)


def save(fig, name):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    fig.savefig(OUTPUT / f"{name}.png", dpi=180, bbox_inches="tight", pad_inches=.085)
    plt.close(fig)


def tick(h):
    return f"{int(h):+}".replace("-", "−") if h else "0"


def events(ax, data, color, shift=0, *, marker="o", size=4.35, cap=2, open_pre=False):
    """Plot the supplied endpoints, including asymmetric intervals if present."""
    e, lo, hi = data.estimate, data.lower, data.upper
    require(np.isfinite([e, lo, hi]).all() and (lo <= e).all() and (e <= hi).all(),
            "Nonfinite estimate or inverted interval")
    ax.errorbar(data.event_year + shift, e, yerr=[e - lo, hi - e],
                fmt=marker, ms=size, mfc="white" if open_pre else color,
                mec=color, mew=.95, color=color, elinewidth=1.05, capsize=cap, zorder=4)


def event_axes(ax, years, *, labels=None, reference=True):
    ax.axvspan(min(years)-.5, -.5, facecolor=WASH, zorder=0)
    ax.axhline(0, color=MUTED, lw=.8, zorder=2)
    ax.axvline(-.5, color="#8f9ba0", ls=(0, (2, 2)), lw=.85, zorder=2)
    if reference:
        ax.plot(-1, 0, "D", ms=5, mfc="white", mec=INK, mew=1.1, zorder=5)
    ax.set_xlim(min(years)-.5, max(years)+.5)
    labels = years if labels is None else labels
    ax.set_xticks(labels, [tick(h) for h in labels])
    ax.tick_params(length=3, width=.7)
    ax.grid(axis="y", color=LINE, lw=.55, alpha=.65)
    ax.yaxis.set_major_locator(MaxNLocator(nbins=6))
    ax.margins(y=.08)


def main_event(data):
    frame = data.sort_values("event_year")
    years = range(int(frame.event_year.min()), int(frame.event_year.max())+1)
    require(set(frame.event_year) == set(years) - {-1}, "Unexpected event window")
    fig, (a, b) = plt.subplots(2, 1, figsize=(10.5, 5.9), sharex=True,
                             height_ratios=[2.05, 1], gridspec_kw={"hspace": .055})
    fig.subplots_adjust(left=.116, right=.996, bottom=.10, top=.915)
    a.set_title("Annual shooting differences after first housing construction in Chicago",
                loc="left", pad=11, fontsize=14)
    event_axes(a, years)
    events(a, frame, BLUE, size=4.6, cap=2.5)
    a.set_ylabel("Shooting incidents\nper switching block group", labelpad=9)
    b.axvspan(min(years)-.5, -.5, facecolor=WASH)
    b.grid(axis="y", color=LINE, lw=.55)
    b.bar(frame.event_year - .195, frame.switchers, width=.36,
          color="#146b72", label="Switching groups")
    b.bar(frame.event_year + .195, frame.controls, width=.36,
          color="#aab5cb", label="Control groups")
    b.set_ylim(0, frame.controls.max()*1.29)
    b.yaxis.set_major_locator(MaxNLocator(nbins=5, integer=True, steps=[1,2,5,10]))
    b.yaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
    b.legend(loc="upper right", ncol=2, fontsize=9.6, handlelength=1.8,
             borderaxespad=.2, columnspacing=1.6)
    b.set_xlabel("Years from first construction", labelpad=6)
    b.set_ylabel("Contributing\nblock groups")
    b.tick_params(labelsize=9.3)
    fig.align_ylabels([a, b])
    save(fig, "citywide-event-study-1")


def cohort_map(df, frame):
    panel = df[df.event_year >= 0]
    matrix = panel.pivot(index="cohort", columns="event_year", values="difference")
    sizes = panel.groupby("cohort").switchers.first()
    require(panel.groupby("cohort").switchers.nunique().eq(1).all(), "Cohort size changes")
    rows = panel.groupby("event_year")[["total_gap", "switchers"]].sum()
    expected = frame[frame.event_year >= 0].set_index("event_year").sort_index()
    np.testing.assert_allclose(rows.total_gap / rows.switchers, expected.estimate, atol=1e-9)
    np.testing.assert_allclose(rows.switchers, expected.switchers)
    require(matrix.index.tolist() == list(range(2012, 2026)) and
            matrix.columns.tolist() == list(range(14)) and len(panel) == 105, "Missing cohort cell")
    values = matrix.to_numpy()
    cmap = LinearSegmentedColormap.from_list("gap", ["#005951", "#43958a", "#f9f8f2",
                                                    "#d79272", "#8c3c2d"], N=257)
    cmap.set_bad("#eeefec")
    limit = np.ceil(np.nanmax(np.abs(values))*10)/10
    norm = Normalize(-limit, limit)
    fig = plt.figure(figsize=(11.3, 7.3))
    ax = fig.add_axes([.134, .106, .856, .726])
    fig.text(.134, .967, "Shooting differences by construction cohort",
             fontsize=17, weight="bold", ha="left")
    fig.text(.134, .923, "Annual shooting incidents per block group relative to groups still untreated, "
             "using the year before construction as the baseline.", fontsize=10.3, color=MUTED)
    fig.text(.134, .887, "Years since first construction", fontsize=10.6, weight="bold")
    ax.imshow(values, cmap=cmap, norm=norm, interpolation="nearest", aspect="auto")
    ax.set_xticks(matrix.columns, [tick(h) for h in matrix.columns])
    ax.set_yticks(range(len(matrix)), [f"{c}   ({sizes[c]:.0f})" for c in matrix.index])
    ax.set_ylabel("First construction year (block groups)", labelpad=10, fontsize=10.8)
    ax.tick_params(axis="both", which="both", length=0)
    ax.tick_params(top=True, labeltop=True, bottom=False, labelbottom=False, pad=6, labelsize=10)
    ax.set_xticks(np.arange(-.5, matrix.shape[1], 1), minor=True)
    ax.set_yticks(np.arange(-.5, matrix.shape[0], 1), minor=True)
    ax.grid(which="minor", color="white", linewidth=1.05)
    ax.spines[:].set_visible(False)
    for j, k in zip(*np.where(np.isfinite(values))):
        value = values[j, k]
        rgb = np.array(cmap(norm(value))[:3])
        luminance = np.where(rgb <= .04045, rgb/12.92, ((rgb+.055)/1.055)**2.4) @ [.2126,.7152,.0722]
        label = f"{value:+.2f}".replace("-", "−") if round(value, 2) else "0.00"
        ax.text(k, j, label, ha="center", va="center", fontsize=10.2,
                color="white" if luminance < .20 else "#10221e")
        if matrix.index[j] + matrix.columns[k] == 2025:
            ax.add_patch(Rectangle((k-.485, j-.47), .97, .94, fill=False,
                                   edgecolor="#263e39", lw=1.3))
    key = fig.add_axes([.134, .052, .255, .014])
    cb = fig.colorbar(plt.cm.ScalarMappable(norm=norm, cmap=cmap), cax=key,
                      orientation="horizontal", ticks=[-limit, 0, limit])
    cb.set_ticklabels([f"−{limit:.2f}", "0", f"+{limit:.2f}"])
    cb.ax.tick_params(length=0, labelsize=9, pad=2)
    cb.outline.set_visible(False)
    fig.text(.463, .056, "Outlined cells = 2025", fontsize=10.5, color=MUTED, va="center")
    fig.text(.703, .056, "Gray = beyond follow-up", fontsize=10.5, color=MUTED, va="center")
    save(fig, "cohort-shooting-differences")


def key_line(color, label, marker="o", filled=True):
    return mpl.lines.Line2D([0], [0], marker=marker, color=color, ms=5.2,
                            linestyle="none", mfc=color if filled else "white", label=label)


def quartiles(data, assessment):
    years = range(int(data.event_year.min()), int(data.event_year.max())+1)
    qs = ["Q1", "Q2", "Q3", "Q4"]
    levels = ["Lowest", "Lower-middle", "Upper-middle", "Highest"]
    numbers = assessment.value_per_acre.quantile([.25,.5,.75])
    a, b, c = ["$" + f"{v:,.0f}" for v in numbers]
    bounds = [f"Up to {a}", f"{a}–{b}", f"{b}–{c}", f"Above {c}"]
    fig = plt.figure(figsize=(10.55, 9.25))
    fig.suptitle("Annual shooting differences by 2010 assessed value per residential acre",
                 fontsize=14.5, weight="bold", y=.989)
    gs = fig.add_gridspec(3, 2, height_ratios=[1,1,1.06], left=.084, right=.992,
                          bottom=.10, top=.887, wspace=.17, hspace=.61)
    panels = [fig.add_subplot(gs[i//2, i%2]) for i in range(4)] + [fig.add_subplot(gs[-1,:])]
    for i, (ax, name) in enumerate(zip(panels, [*qs,"Pooled"], strict=True)):
        rows = data[data["sample"] == name].sort_values("event_year")
        require(rows.event_year.is_unique and not rows.empty, "Missing series")
        event_axes(ax, years, labels=[h for h in [-8,-5,-3,-1,0,3,6,9,13] if h in years])
        ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
        ax.tick_params(labelsize=9.3)
        at_zero = int(rows[rows.event_year.eq(0)].switchers.item())
        support = f"{at_zero} groups at onset, {int(rows.switchers.iloc[-1])} at {tick(rows.event_year.iloc[-1])}"
        if name != "Pooled":
            events(ax, rows, BLUE, size=3.85, cap=1.75)
            title = f"{name}  ·  {levels[i]} assessed values"
            support = f"{bounds[i]}   ·   {support}"
        else:
            compare = data[data["sample"] == "Unrestricted"]
            ax.plot(compare.event_year, compare.estimate, "x", color=RUST, ms=6, mew=1.3, zorder=5)
            events(ax, rows, TEAL, size=4.35)
            title = "Pooled across quartiles"
            ax.legend(handles=[key_line(TEAL, "Within-quartile controls"),
                               key_line(RUST, "Unrestricted controls, same groups", "x")],
                      loc="lower right", bbox_to_anchor=(1.01, 1.012), fontsize=9.45,
                      handletextpad=.13, borderaxespad=0)
        ax.text(0, 1.176, title, fontsize=11.8, weight="bold", transform=ax.transAxes)
        ax.text(0, 1.048, support, color=MUTED, fontsize=9.75, transform=ax.transAxes)
    fig.supylabel("Difference in annual shooting incidents per switching block group", x=.003, fontsize=11.5)
    fig.supxlabel("Years from first construction", y=.038, fontsize=11.5)
    fig.text(.5, .008, "Scales differ by panel. Diamonds mark the reference year. Bars show pointwise 95% confidence intervals.",
             ha="center", color=MUTED, fontsize=10)
    save(fig, "assessed-per-acre-quartiles")


def spatial(data):
    fig, axes = plt.subplots(1, 2, figsize=(10.3, 4.43), sharey=True)
    fig.subplots_adjust(left=.084, right=.991, bottom=.139, top=.769, wspace=.07)
    titles = ["First conversion in the block group", "First conversion in a neighboring group"]
    for ax, kind, title, color in zip(axes, ["Own","Next door"], titles, [BLUE,RUST], strict=True):
        frame = data[(data.exposure == kind) & (data.event_year != "All post years")].copy()
        frame.event_year = frame.event_year.astype(int)
        require(sorted(frame.event_year) == list(range(-5,14)), "Unexpected spatial support")
        event_axes(ax, range(-5,14), labels=[-5,-3,-1,0,2,4,6,8,10,13], reference=False)
        for before in (False, True):
            part = frame[(frame.event_year < 0) == before]
            events(ax, part, color, open_pre=before, size=4, cap=2.1)
        ax.set_title(title, fontsize=11.45, pad=9)
        ax.tick_params(labelsize=9.3)
    axes[0].set_ylabel("Difference in shooting incidents\nper block group per year")
    fig.supxlabel("Years from first conversion", fontsize=11, y=.01)
    fig.suptitle("Shooting incidents before and after housing construction",
                 fontsize=14.6, weight="bold", y=.985)
    save(fig, "adjacent-block-groups")


def draw(ax, shapes, color, edge="white", width=.17, hatch=None):
    polygons = [patch_from_polygon(p) for p in sh.get_parts(shapes.to_numpy(copy=True)) if p.geom_type == "Polygon"]
    require(len(polygons) >= len(shapes), "Missing polygon")
    ax.add_collection(PatchCollection(polygons, facecolor=color, edgecolor=edge, linewidth=width,
                                      hatch=hatch, clip_on=True))


def geography(ax, *, land=False, scale=True, lake=True):
    ax.set_xlim(1085000 if land else 1090100, 1206300)
    ax.set_ylim(1812700, 1952900)
    ax.set_aspect("equal", adjustable="box")
    ax.set_axis_off()
    if lake:
        ax.text(1191450, 1915400, "Lake\nMichigan", ha="center", va="center",
                color="#577383", fontsize=10.3, style="italic")
    if scale:
        x, y = 1094200, 1817800
        ax.plot([x,x+26400], [y,y], color=INK, marker="|", lw=1.1, mew=1, ms=6)
        ax.text(x+13200, y+1350, "5 miles", ha="center", va="bottom", fontsize=9.1)


def switcher_map(years, land):
    fig, ax = plt.subplots(figsize=(6.95, 8.1))
    fig.subplots_adjust(left=.002, right=.998, bottom=.002, top=.996)
    geography(ax, land=True)
    labels = []
    for mask, color, title in [(years.between(2012,2025), "#167d85", "Switcher"),
                               (years == 9999, "#d8e0e4", "Non-switcher"), (years == 2011, "#e7a34e", "Excluded in 2011")]:
        draw(ax, land[mask], color, width=.25)
        labels.append(Patch(facecolor=color, label=f"{title}  ({mask.sum():,})"))
    lg = ax.legend(handles=labels, loc="lower left", bbox_to_anchor=(.051,.09), fontsize=10.9,
                   labelspacing=.58, handlelength=1.3, handletextpad=.45, borderaxespad=0,
                   title="First housing conversion", title_fontsize=11.7, alignment="left")
    lg.get_title().set_weight("bold")
    save(fig, "switcher-map")


def periods_map(years, city):
    borders = pd.read_csv(DATA / "community_areas.csv.gz").boundary_wkt.map(sh.from_wkt)
    fig, axes = plt.subplots(1, 2, figsize=(9.4, 6.73))
    fig.subplots_adjust(left=.005, right=.995, bottom=.003, top=.843, wspace=.032)
    for ax, period, color in zip(axes, [(2012, 2019), (2020, 2025)], ["#68688c", "#07796e"], strict=True):
        mask = years.between(*period)
        geography(ax, scale=False)
        draw(ax, city, "#f3f2eb", "none")
        draw(ax, city[mask], color, width=.24)
        draw(ax, borders, "none", "#939991", .28)
        ax.set_title(f"{period[0]}–{period[1]}  ·  {mask.sum()} block groups",
                     color=color, fontsize=12.9, weight="bold", pad=8)
    fig.suptitle("First housing construction on previously vacant land",
                 fontsize=15.5, weight="bold", y=.982)
    save(fig, "early-recent-switchers")


def value_map(years, city, assessment):
    fig, ax = plt.subplots(figsize=(6.95, 8.13))
    fig.subplots_adjust(left=.002, right=.998, bottom=.002, top=.996)
    geography(ax)
    unranked = city[years.ne(2011)].index.difference(assessment.index)
    require(set(assessment.index) <= set(city.index[years != 2011]), "Wrong assessed-value population")
    colors = ["#f5dd89", "#87c6a4", "#338693", "#224567"]
    labels = []
    for q, label, color in zip(range(1,5), ["Q1  ·  Lowest", "Q2", "Q3", "Q4  ·  Highest"], colors, strict=True):
        members = assessment.index[assessment.quartile == q]
        draw(ax, city.loc[members], color)
        labels.append(Patch(facecolor=color, label=label))
    draw(ax, city[years == 2011], "#d5d7d5", edge="#a0a8a5", width=.20)
    draw(ax, city.loc[unranked], "white", "#616968", .4, "////")
    labels += [Patch(facecolor="white", edgecolor="#616968", hatch="////", label="Unranked"),
               Patch(facecolor="#d5d7d5", edgecolor="#a0a8a5", label="Excluded in 2011")]
    lg = ax.legend(handles=labels, loc="lower left", bbox_to_anchor=(.018,.081), fontsize=10.8,
                   labelspacing=.47, handletextpad=.55, handlelength=1.5, alignment="left",
                   title="2010 assessed value\nper residential acre", title_fontsize=12.25)
    lg.get_title().set_weight("bold")
    downtown = Transformer.from_crs(4326, 3435, always_xy=True).transform(-87.62780610570387,41.882042038691424)
    ax.scatter(*downtown, marker="D", color="#292b2b", edgecolor="white", s=37, linewidths=.9, zorder=4)
    ax.annotate("State & Madison", downtown, xytext=(1181700,1902590), fontsize=10,
                va="center", ha="left", color=INK,
                arrowprops=dict(arrowstyle="-", lw=.8, color=INK),
                path_effects=[pe.withStroke(linewidth=2, foreground="white")])
    save(fig, "assessed-value-quartiles")



def vacancy_map(city, onset, v, cuts):
    missing = onset[onset.ne(2011)].index.difference(v.index)
    fig, ax = plt.subplots(figsize=(6.95,8.13))
    fig.subplots_adjust(left=.002,right=.998,bottom=.002,top=.996)
    geography(ax)
    # Match the value map's legend from top to bottom. High vacancy and
    # low assessed value share the yellow endpoint, with ranks unchanged.
    colors = ["#f5dd89","#87c6a4","#338693","#224567"]
    mid, top = (f"{v:.2%}" for v in cuts[1:])
    labels = ["0%", f">0% to {mid}", f">{mid} to {top}", f">{top}"]
    keys = []
    for q,color in zip(range(4,0,-1),colors,strict=True):
        label=labels[q-1]
        draw(ax,city.loc[v.index[v.quartile.eq(q)]],color)
        keys.append(Patch(facecolor=color,label=f"Q{q}  ·  {label}"))
    draw(ax,city[onset.eq(2011)],"#d5d7d5",edge="#a0a8a5",width=.20)
    draw(ax,city.loc[missing],"white","#616968",.4,"////")
    keys.extend([Patch(facecolor="white",edgecolor="#616968",hatch="////",label="No study plots"),
                 Patch(facecolor="#d5d7d5",edgecolor="#a0a8a5",label="Excluded in 2011")])
    legend = ax.legend(handles=keys,loc="lower left",bbox_to_anchor=(.018,.081),
                       fontsize=10.8,labelspacing=.47,handletextpad=.55,handlelength=1.5,
                       alignment="left",title="Share of study plots\nvacant in 2010",title_fontsize=12.25)
    legend.get_title().set_weight("bold")
    downtown = Transformer.from_crs(4326,3435,always_xy=True).transform(-87.62780610570387,41.882042038691424)
    ax.scatter(*downtown,marker="D",color="#292b2b",edgecolor="white",s=37,linewidths=.9,zorder=4)
    ax.annotate("State & Madison",downtown,xytext=(1181700,1902590),fontsize=10,
                va="center",ha="left",color=INK,arrowprops=dict(arrowstyle="-",lw=.8,color=INK),
                path_effects=[pe.withStroke(linewidth=2,foreground="white")])
    save(fig, "vacancy-share-map")


def vacancy_panel(data, v, cuts, s):
    levels = ["Lowest", "Second", "Third", "Highest"]
    labels = ["0%", f"Above 0% to {cuts[1]:.2%}", f"Above {cuts[1]:.2%} to {cuts[2]:.2%}",
              f"Above {cuts[2]:.2%}"]
    fig=plt.figure(figsize=(10.55,9.25))
    fig.suptitle("Annual shooting differences by 2010 vacancy share",
                 fontsize=14.5, weight="bold", y=.989)
    grid=fig.add_gridspec(3,2,height_ratios=[1,1,1.06],left=.084,right=.992,bottom=.10,
                          top=.887,wspace=.19,hspace=.61)
    axes=[fig.add_subplot(grid[i//2,i%2]) for i in range(4)]+[fig.add_subplot(grid[2,:])]
    years=range(-8,14)
    for i, (ax, key) in enumerate(zip(axes, ["Q1","Q2","Q3","Q4","Pooled"], strict=True)):
        part = v[v.quartile.eq(i+1)] if i<4 else v
        row = s.loc[key]
        subset=data[data["sample"].eq(key)].sort_values("event_year")
        post = subset[subset.event_year.ge(0)]
        require(len(part)==row.groups and part.first_year.count()==row.switchers
                and (2026-part.first_year).sum()==row.treated_group_years==post.switchers.sum()
                and subset.event_year.is_unique, "Different exposure counts")
        np.testing.assert_allclose(post.estimate @ post.switchers / post.switchers.sum(), row.estimate, atol=1e-9)
        np.testing.assert_array_equal(post.switchers,[(part.first_year<=2025-h).sum() for h in post.event_year])
        event_axes(ax,years,labels=[-8,-5,-3,-1,0,3,6,9,13])
        ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
        ax.tick_params(labelsize=9.3)
        last=post.iloc[-1]
        support=f"{int(row.switchers)} groups at onset, {int(last.switchers)} at {tick(last.event_year)}"
        if i<4:
            band = ["Lowest", "Lower-middle", "Upper-middle", "Highest"][i]
            title=f"{key}  ·  {band} vacancy share"
            support=labels[i]+"   ·   "+support
            events(ax,subset,BLUE,size=3.85,cap=1.75)
        else:
            compare=data[data["sample"].eq("Unrestricted")]
            ax.plot(compare.event_year,compare.estimate,"x",color=RUST,ms=6,mew=1.3,zorder=5)
            events(ax,subset,TEAL,size=4.35)
            title="Pooled across quartiles"
            ax.legend(handles=[key_line(TEAL,"Within-quartile controls"),
                               key_line(RUST,"Unrestricted controls, same groups","x")],
                      loc="lower right",bbox_to_anchor=(1.01,1.012),fontsize=9.45,
                      handletextpad=.13,borderaxespad=0)
        ax.text(0,1.176,title,fontsize=11.8,weight="bold",transform=ax.transAxes)
        ax.text(0,1.048,support,color=MUTED,fontsize=9.45,transform=ax.transAxes)
    fig.supylabel("Difference in annual shooting incidents per switching block group",x=.003,fontsize=11.5)
    fig.supxlabel("Years from first construction",y=.038,fontsize=11.5)
    fig.text(.5,.008,"Scales differ by panel. Diamonds mark the reference year. Bars show pointwise 95% confidence intervals.",
             ha="center",color=MUTED,fontsize=10)
    save(fig, "vacancy-share-quartiles")


CODES = {"R":"Housing", "V":"Vacant land", "C":"Construction", "N":"Nonresidential",
         "B":"Use unknown", "A":"Accessory", "Y":"Side yard", "O":"Other open"}


def confusion(result):
    mat = np.asarray(result["matrix"])
    included = (mat.sum(axis=1)+mat.sum(axis=0))>0
    keep = np.flatnonzero(included)
    labels = [list(CODES.values())[i] for i in keep]
    mat = mat[included][:,included]
    n = len(mat)
    totals = mat.sum(axis=1)
    shares = mat/totals[:,None]
    colors = LinearSegmentedColormap.from_list("incidence",["#f1f6f5","#a0d8cd","#418d83","#115c56"])
    dark="#18322e"
    fig = plt.figure(figsize=(9.3,5.35), facecolor="white")
    ax = fig.add_axes([.18,.05,.79,.745])
    ax.set(xlim=(-.5,n+.5),ylim=(n-.5,-.5))
    for i in range(n):
        for j in range(n):
            ax.add_patch(plt.Rectangle((j-.5,i-.5),1,1,facecolor=colors(shares[i,j]),
                                       edgecolor="white",linewidth=1.5))
            ax.text(j,i,format(mat[i,j],","),ha="center",va="center",fontsize=12,
                    color="white" if shares[i,j]>.57 else dark,
                    weight="bold" if i==j else "normal")
        ax.text(n,i,format(totals[i],","),ha="center",va="center",fontsize=11.5,weight="bold",color=dark)
        ax.text(-.60,i,labels[i],ha="right",va="center",fontsize=11,color=dark)
    top=["Housing","Vacant\nland","Construction","Nonresidential","Accessory","Side\nyard","Other\nopen","Total"]
    require(keep.tolist()==[0,1,2,3,5,6,7],"Unexpected classes for matrix")
    for j,t in enumerate(top):
        ax.text(j,-.68,t,ha="center",va="bottom",fontsize=9.2,color=dark)
    ax.text((n-1)/2,-1.93,"Predicted state",color=dark,weight="bold",fontsize=12,ha="center",va="bottom")
    ax.text(-.60,-.68,"Reviewed state",color=dark,weight="bold",fontsize=11,ha="right",va="bottom")
    ax.plot([-.5,n-.5],[-1.78,-1.78],color="#769d97",lw=.9,clip_on=False)
    ax.set_axis_off()
    save(fig,"heldout-confusion")


def community(area_totals):
    fig, ax = plt.subplots(figsize=(8.3, 5.2), layout="constrained")
    x, y = area_totals.vacant_pct, area_totals.victims_per_100k
    slope, intercept = np.polyfit(x, y, 1)  # Equal weight for each community area
    ends = np.array([x.min(), x.max()])
    ax.plot(ends, intercept + slope * ends, color="#37665c")
    ax.scatter(x, y, color="#285866", s=30, edgecolor="white", linewidth=0.5)
    left_labels = {"West Garfield Park", "Fuller Park", "East Garfield Park", "Englewood", "West Englewood",
                   "Washington Park", "West Pullman", "Woodlawn", "Douglas"}
    for row in area_totals[(y > 300) | (x > 20)].itertuples():
        left = row.community_name in left_labels
        ax.annotate(row.community_name, (row.vacant_pct, row.victims_per_100k),
                    xytext=(-5 if left else 5, 4), textcoords="offset points",
                    ha="right" if left else "left", fontsize=8.5)
    ax.set(xlabel="Share of eligible residential plot-years vacant (%)",
           ylabel="Annual shooting victims per 100,000 residents")
    ax.spines[["right", "top"]].set_visible(False)
    save(fig,"community-regression")


def homicide(df, counts):
    from matplotlib.lines import Line2D
    ink='#18323E'
    sub='#445C68'
    teal='#006F65'
    rust='#B1501A'
    fig,axes=plt.subplots(1,2,figsize=(11,5.95),sharey=True)
    fig.subplots_adjust(left=.101,right=.979,top=.725,bottom=.218,wspace=.072)
    fig.text(.037,.933,'Shooting differences by historical homicide burden',size=19.3,weight='bold',color=ink,ha='left')
    fig.text(.038,.873,'Each homicide victim from 2000 through 2010 counts equally in the block group’s total.',size=10.3,color=sub)
    styles=[('Higher burden',-.093,teal,'o'),('Lower burden',.093,rust,'s')]
    for ax,period in zip(axes,['2014-2019','2020-2024']):
        tab=df[df.period.eq(period)]
        n=counts.loc[period]
        ax.set_ylim(-.92,.77)
        ax.set_xlim(-3.46,1.49)
        ax.axvspan(-3.46,-.5,facecolor='#F0F5F6',edgecolor='none',zorder=0)
        ax.axvline(-.5,color='#96AAB2',linewidth=1,linestyle=(0,(3,3)),zorder=2)
        ax.set_axisbelow(True)
        ax.set_yticks(np.arange(-.75,.76,.25))
        ax.set_yticklabels(['−0.75','−0.50','−0.25','0','0.25','0.50','0.75'])
        ax.grid(axis='y',color='#D7E0E4',linewidth=.7,zorder=1)
        ax.axhline(0,color='#4D646F',lw=1.07,zorder=2)
        for label,shift,c,shape in styles:
            rows=tab[tab.half.eq(label)].sort_values('event_year')
            x=rows.event_year.to_numpy()
            assert x.tolist()==[-3,-2,0,1]
            values=rows.estimate.to_numpy()
            err=np.vstack([values-rows.lower.to_numpy(),rows.upper.to_numpy()-values])
            ax.errorbar(x+shift,values,yerr=err,fmt=shape,ms=7.8,color=c,markeredgecolor=c,markeredgewidth=1.22,
                        capsize=4,elinewidth=1.65,zorder=4)
        ax.plot([-1],[0],marker='D',ms=7.4,mec=ink,mfc='white',markeredgewidth=1.8,zorder=5)
        ax.set_xticks([-3,-2,-1,0,1],['−3','−2','−1','0','+1'])
        ax.tick_params(axis='both',length=0,pad=6,colors=sub,labelsize=10.5)
        for k in ('top','right','left'):ax.spines[k].set_visible(False)
        ax.spines['bottom'].set_color('#A3B4BC')
        ax.text(0,1.132,'First construction in '+period.replace('-','–'),transform=ax.transAxes,size=12.8,weight='bold',color=ink)
        ax.text(0,1.043,f"{int(n.higher_switchers)} higher-burden and {int(n.lower_switchers)} lower-burden switchers",transform=ax.transAxes,size=9.6,color=sub)
    axes[0].set_ylabel('Annual shooting difference\nper switching block group',size=11.1,color=ink,labelpad=8)
    legend=[Line2D([0],[0],marker=m,color=c,ls='none',ms=8,label={'Higher burden':'2 or more homicide victims','Lower burden':'0 or 1 homicide victim'}[l]) for l,_,c,m in styles]
    legend.append(Line2D([0],[0],marker='D',ms=6.8,mec=ink,markeredgewidth=1.6,mfc='white',ls='none',label='Reference year'))
    fig.text(.542,.134,'Years from first construction',ha='center',size=11,color=ink)
    fig.legend(handles=legend,ncol=3,frameon=False,loc='center',bbox_to_anchor=(.542,.082),
               handletextpad=.24,columnspacing=2.05,fontsize=10.7,labelcolor=ink)
    fig.text(.542,.019,'Whiskers show 95% confidence intervals. Each comparison uses block groups in the same category with no conversion yet.',ha='center',size=9,color=sub)
    save(fig, "homicide-burden-event-study")



def outcomes(df):
    def series(ax, sample, color):
        rows = df.loc[sample].reset_index()
        steps = range(int(rows.event_year.min()), int(rows.event_year.max())+1)
        event_axes(ax, steps)
        events(ax, rows, color, size=5, cap=3)
        ax.set_xlabel("Years from first construction")
    fig, ax = plt.subplots(figsize=(7.4, 4.4), layout="constrained")
    series(ax, "ShotSpotter", BLUE)
    ax.set_ylabel("Annual difference in alerts per block group")
    ax.set_title("ShotSpotter alerts, 2018–2023", loc="left")
    save(fig, "shotspotter-event-study")
    fig, axes = plt.subplots(1, 2, figsize=(10, 4.3), sharey=True, layout="constrained")
    for ax, name, title, color in zip(axes, ["Proactive calls", "Proactive calls excluding outlier"],
            ["All eligible groups", "Excluding the North Lawndale outlier"], [BLUE, TEAL], strict=True):
        series(ax, name, color)
        ax.set_title(title, fontsize=11.2, pad=12)
    axes[0].set_ylabel("Annual difference in calls per block group")
    fig.suptitle("Proactive 911 calls, 2022–2025", weight="bold")
    save(fig, "proactive-911-sensitivity")


def draw_all(panel, study, extra):
    import descriptive
    import robustness

    community(descriptive.community())
    confusion(json.loads((DATA / "validation.json").read_bytes()))
    event = study["event"].reset_index()
    main_event(event)
    cohort_map(study["cohort_event"], event)
    geometry = pd.read_csv(DATA / "block_group_maps.csv.gz", dtype={"group":str}, index_col="group").sort_index()
    years = panel.groupby("group").cohort.first().sort_index()
    require(geometry.index.equals(years.index), "Check group boundaries")
    city = geometry.city_wkt.map(sh.from_wkt)
    switcher_map(years, geometry.land_wkt.map(sh.from_wkt))
    periods_map(years, city)
    base = robustness.baseline()
    assess = base.dropna(subset=["assessed_quartile"]).rename(columns={"assessed_quartile":"quartile"})
    vacant = base.dropna(subset=["vacancy_quartile"]).rename(columns={"vacancy_quartile":"quartile"})
    vacant = vacant.assign(first_year=years.where(years.lt(9999)))
    cuts = vacant.vacancy_share.quantile([.25,.5,.75]).tolist()
    vacancy_map(city, years, vacant, cuts)
    value_map(years, city, assess)

    def endpoints(df):
        return df.reset_index().rename(columns={"lower95":"lower", "upper95":"upper"})

    vacancy_panel(endpoints(extra["quartile_events"].loc["vacancy"]), vacant, cuts,
                  extra["quartiles"].loc["vacancy"])
    quartiles(endpoints(extra["quartile_events"].loc["assessed"]), assess)
    counts = {}
    for start, end in [(2014, 2019), (2020, 2024)]:
        high = base.high_burden[years.reindex(base.index).between(start, end)]
        counts[f"{start}-{end}"] = dict(higher_switchers=high.sum(), lower_switchers=(~high).sum())
    homicide(endpoints(extra["homicide"]), pd.DataFrame.from_dict(counts, orient="index"))
    spatial(endpoints(extra["spillovers"]))
    outcomes(endpoints(extra["outcome_events"]).set_index("sample"))
    return OUTPUT
