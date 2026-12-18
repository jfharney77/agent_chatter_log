"""Small built-in word lists used by the readability heuristics.

These are deliberately short. They only need to tell "a sentence a person
wrote" apart from "a string a person did not write"; they are not a dictionary.
"""

# Function words: in ordinary prose a large share of tokens are these.
FUNCTION_WORDS = frozenset(
    """
    a about above after again against all also am an and any are as at be because
    been before being below between both but by can could did do does doing down
    during each few for from further had has have having he her here hers him his
    how i if in into is it its itself just me more most my no nor not now of off on
    once only or other our ours out over own same she should so some such than that
    the their them then there these they this those through to too under until up
    very was we were what when where which while who whom why will with would you
    your yours let lets please thanks thank yes need needs use using via per
    """.split()
    # Spanish, French, German, Portuguese, Italian, Dutch
    + """
    el la los las un una unos unas y o de del al en con por para que es son esta
    este eso como pero mas muy se su sus lo le les ya no si
    le la les un une des et ou de du au aux en dans avec pour que qui est sont ce
    cette pas plus mais il elle nous vous ils elles je tu sur
    der die das ein eine und oder zu mit von fur ist sind nicht auch aber wie im
    am den dem des ich du er sie wir ihr es auf aus bei nach
    o a os as um uma e ou de do da dos das em com por para que nao mais mas como
    il lo la gli le un una e o di da in con per che non piu ma come sono
    de het een en of in op met voor dat niet is zijn
    """.split()
)

# A few hundred very common English content words, to give short technical
# messages ("Run tests. Fix lint.") credit even without many function words.
COMMON_WORDS = frozenset(
    """
    ok okay add added adds agent agents all answer api app apply args array ask asked
    assistant back bad base begin best block body bool branch bug build built call
    called calls case change changed changes check checked class clean clear cli
    client close code command commit config content context continue copy count
    create created current data date debug default delete diff dir directory doc
    docs done edit empty end error errors event example exit fail failed false fast
    field file files find first fix fixed folder found function get give go good
    great help here id import info input install item items json key keys know last
    lead line lines list load local log look main make message messages method
    model mode name new next node note null number object open option options order
    output page pass passed path plan point print project prompt pull push query
    read ready reason remove repo request requests result results return review run
    running save search see send server set setup show size source start state
    status step steps stop string summary system task tasks test tests text thing
    think time today todo tool tools true try type update user value values version
    view wait want way well work working write wrong
    """.split()
)

ALL_WORDS = FUNCTION_WORDS | COMMON_WORDS
