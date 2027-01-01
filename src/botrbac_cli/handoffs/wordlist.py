"""The 1024 words two people compare (words.py). Written for this: three to nine letters, plain,
none that differs from another by one letter, or sounds like another, or begins another.

The order is part of what both computers work out: never add, remove or move one. A new list
needs a new `words.LABEL`.
"""

WORDS: tuple[str, ...] = tuple(
    """
acorn active actor adjust admiral admire adopt adventure agile agree airport album alcove
almond alpaca alphabet amber anchor ancient ankle answer antelope antenna anthem appear
applaud apple apricot apron aquarium arch arena armchair arrive arrow artist assist athlete
atlas attic author autumn avenue avocado awake badger bagpipe baker balance balcony balloon
bamboo banana bandage banjo barber barn barrel basil basket bathtub battery beacon bean beaver
become beetle beetroot begin believe bell belong bench bicycle binder birthday biscuit bison
blanket blizzard blossom boat bold bonfire bonnet book borrow bottle boulder bounce bouquet
bowtie bracelet branch brave breathe breeze brick bridge bright broad broccoli broom brush
bubble bucket buckle buffalo build bundle busy butter button cabbage cabin cactus calendar
calm camel camera campfire canal canary candle canoe canteen canvas canyon capsule captain
caramel caravan careful cargo caribou carpet carry cartoon cashew castle catalog catch cave
celery cello century chalk chapel chariot cheerful cheese cheetah chef cherry chess chestnut
chicken chimney chipmunk choose cinema cinnamon circle circus citizen clarinet clay clean
clever cliff climb clock cloud clove coach cobra cobweb coconut cocoon coffee collar collect
comb comet compare compass concert condor connect cookie copper coral corner corridor cosmic
costume cottage cotton cougar coyote cozy cradle crane crater crayon cream create credit
crescent cricket crisp crouton crown crystal cube cuckoo cucumber cupboard cupcake curious
curly curtain cushion custard cylinder daffodil daisy dam dance dapper decent decide deep
deliver dentist describe desk diamond diary dinner dinosaur diploma discover distant divide
doctor dolphin dome donkey door double dozen drawer drift drive drum dumpling dust dynamo
eager eagle early earring earth easy echo eclipse editor eggplant elbow electric elegant
elephant elevator eleven emblem emerald empty encore endless engine enjoy enter envelope equal
equator escape espresso evening exact examine expert explain explore fabric factory falcon
famous fancy farmer fast feather fence fennel fern ferret ferry festival festive fiddle fifty
fig finch finish firework flag flamingo flannel float fluffy flute fly foam follow football
forest fork formula fortress forty fossil fountain fox fragment frame freckle fresh friendly
frog frost frozen gadget galaxy gallery garage garden garlic garment gate gather gazebo
gazelle gecko gemstone gentle geyser giant giggle ginger giraffe give glacier glad glasses
glide globe glossy glow glue goblet golden gondola goose gorilla graceful granite grape grass
gravel gravy guess guitar hammer hammock hamster handy happy harmony harness harp harvest hat
haystack hazelnut hedgehog helmet helpful heron hexagon highway hike hill hinge hobby holiday
honest honey hop horizon hornet horse hospital hotel huge humble hundred hungry iceberg icicle
ideal igloo iguana imagine improve include indigo insect insight invent invite island ivory
ivy jackal jacket jaguar janitor jasmine jelly jewel jigsaw jockey journal journey joyful
judge juggler juice jukebox jumbo jump jungle kale kangaroo kayak ketchup kettle keyboard
kilogram kind kitchen kite kiwi knapsack knee knit knuckle koala ladder ladybird lagoon lake
lamp lantern laptop large lasso laugh laundry lava lavender lawn lawyer lazy learn leave ledge
lemon lemur lend lentil leopard lettuce library licorice lift lilac lily lime linen listen
little lively lizard llama lobster local locket lollipop lotus lucky luggage lullaby lumber
lunch machine magic magnet magpie mailbox major manage mandolin mango manual maple marathon
marble marigold market mascot mattress maze meadow measure mechanic medicine meerkat mellow
melody melon member merchant mermaid message meteor method midday midnight mighty milk million
mineral minute mirror mix modern moment mongoose morning mosaic mosquito moss moth motion
motor mouse move muffin mural museum mushroom music mystery napkin nature necklace nectar
needle network newt nickel nimble ninety noble noodle normal notebook notice nugget nurse
nutmeg oatmeal object oboe observe ocean octopus offer office official omelet onion opal
orange orbit orchard orchid oregano ostrich otter oven owl oxygen oyster ozone paddle paint
pajamas palace palette pamphlet pancake panda panther pantry papaya paper paprika parade
parasol parcel park parrot parsley passport pasta pattern pavement peach peacock peanut pearl
pebble pelican pencil pendulum penguin pepper perfect perform perfume pianist piano pickle
picnic pigeon pigment pillow pilot pinecone pinwheel pipe pizza planet plank platform platypus
playful plaza plum plywood poet polish polite pollen pony popcorn poppy popular porch porridge
portal portrait postcard poster postman potato pottery powder practice prairie prepare pretzel
prince prism promise protect proud provide publish pudding pulley pulse puma pumpkin puppet
purple push puzzle pyramid quarry quarter quartz quick quilt quinoa quiver quiz rabbit raccoon
radar radio radish raft railway rainbow raincoat raisin rapid rattle raven razor ready receive
recipe referee refuge regular reindeer relay remember repair repeat replica reptile rescue
rest return rhino rhubarb rhythm ribbon rice river robin robot roof rooster rope rosemary
rough round rowboat royal ruby rudder rug rustic saffron sailor salad salmon salt sandal
sandwich sapphire sardine satchel sausage sawdust scale scarf scarlet scholar school scissors
scooter screen script seagull seahorse search season seaweed seesaw segment serious sesame
seventy shadow shampoo shark sheep shelf shepherd shield shiny shoelace shoulder shovel
shuttle sidewalk signal silent silver simple siren sixty skate skeleton sketch skip skylight
skyline sled sleepy slipper slogan smile smooth snorkel snow snug society sofa solid solve
sorbet soup sparrow speak special spectrum speedy sphere spider spinach splash sponge spoon
spring square squash squeeze squid squirrel stadium stamp stand starfish start statue steady
steam stencil sticker stir stone stork street stretch strong student studio sturdy sugar
suitcase summer sundial sunny sunrise sunset surgeon surprise sushi swallow swan sweater swift
swim swing symphony syrup table tadpole tapestry taxi teacher teapot temple tennis tent
terrace textbook theory thermos thimble think thirty thistle thousand thread throw thumb
thunder ticket tidy tiger timber tinsel title toast tomato tomorrow topaz tornado tortilla
tortoise toucan tourist tower toy tractor traffic trail transit trapeze treasure tree trellis
triangle tricycle trolley trombone trophy trumpet tulip tunnel turnip turtle tuxedo twelve
twenty twig twilight typhoon ukulele umbrella umpire unicorn uniform universe unlock upbeat
useful vacuum valley vanilla vase vehicle velvet veranda vessel video village vinegar violet
violin viper visit vitamin vivid volcano voyage vulture waffle wagon walk wallet walnut walrus
wander wardrobe warm wash water weasel wheel whisper wicker wild windmill window winter wisdom
wise wolf wombat wool workbook workshop wreath yacht yak yogurt young zebra zeppelin zesty
zigzag zipper zodiac zucchini
""".split()  # noqa: SIM905 - one word to a line would be a thousand lines
)
