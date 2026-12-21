while :
do
    scrapy crawl telegram -a channels_file=channels.json -a hours=24
    sleep 300
done
