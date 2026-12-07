$if(title)$
#set document(title: [$title$], author: ($for(by-author)$"$it.name.literal$",$endfor$))
$endif$

$definitions.typ()$

$typst-template.typ()$

// Give the thesis its own title page while retaining Quarto's article layout for the text.
#let manuscript = article
#let article(title: none, authors: (), ..options) = manuscript(..options.named(), [
  #page(numbering: none, margin: 1in)[
    #set text(size: 12pt, hyphenate: false)
    #set par(justify: false, leading: 0.68em)
    #align(center)[
      #block(width: 5in)[#text(size: 17pt, weight: "bold", title)]
      #v(2cm)
      BY
      #v(0.5cm)
      #for person in authors [
        #person.name \
        #person.affiliation
      ]
      #v(2cm)
      THESIS
      #v(1cm)
      Chicago, Illinois \
      $thesis.year$
    ]
  ]
  #counter(page).update(1)
  #options.pos().first()
])

$typst-show.typ()$

#set figure.caption(separator: [. ])
#show figure.caption: set text(size: 10pt)
#show figure.where(kind: table): set text(size: 9.5pt)
#show figure.where(kind: table): set par(justify: false)
#set table(inset: (x: 4pt, y: 3pt))
#show table.cell.where(y: 0): set text(weight: "bold", hyphenate: false)

// Reserve space for long labels in tables with short numeric entries.
#let table-columns(fig, widths) = {
  show table: t => if t.columns == widths { t } else {
    table(columns: widths, align: t.align, ..t.children)
  }
  fig
}
#show <tbl-city-ownership>: fig => table-columns(fig, (58%, 17%, 25%))
#show <tbl-annual-land-use>: fig => table-columns(fig, (7%, 14%, 13%, 16%, 10%, 14%, 15%, 11%))

// The illustrated definitions span pages. Repeat the column headings on each.
#show figure.where(kind: table): set block(breakable: true)
#show <tbl-site-states>: set block(breakable: true)
#show <tbl-site-states>: it => { pagebreak(weak: true); it }

#show <fig-community>: set image(width: 90%)
#show <fig-first-conversions>: set image(width: 65%)
#show <fig-assessed-value-quartile-map>: set image(width: 71%)
#show <fig-assessment-quartile-studies>: set image(width: 90%)

#show <data-construction>: it => { pagebreak(weak: true); it }
#show <appendix-data-construction>: it => { pagebreak(weak: true); it }
#show <appendix-robustness>: it => { pagebreak(weak: true); it }
#show <references>: it => { pagebreak(weak: true); it }

$for(header-includes)$
$header-includes$
$endfor$

$for(include-before)$
$include-before$
$endfor$

$body$

$notes.typ()$

$biblio.typ()$

$for(include-after)$
$include-after$
$endfor$
